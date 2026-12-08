"""Контроль без обновления, затем по пять опытов Recreate и Blue-Green."""

import asyncio
import csv
import json
import shutil
import sys
import traceback
from datetime import datetime, timezone
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "load"))
from generate import generate
from analyze import read_csv, summarize, write_report
from cluster import Cluster
from resources import collect, snapshot


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Experiment:
    def __init__(self):
        self.config = yaml.safe_load((ROOT / "experiments/config.yaml").read_text())
        self.load_config = yaml.safe_load((ROOT / "load/config.yaml").read_text())
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        self.folder = ROOT / "results" / stamp
        self.folder.mkdir()
        self.session_file = self.folder / "session.json"
        self.session = {
            "started_at": now(), "status": "running", "mode": "full",
            "config": self.config, "load_config": self.load_config, "trials": [],
        }
        self.cluster = Cluster(self.config, self.folder)

    def save(self):
        self.session_file.write_text(json.dumps(self.session, ensure_ascii=False, indent=2))
        write_report(self.session_file)

    async def check_v1(self, client):
        """Перед нагрузкой убедиться, что v1 готова и её ресурсы видны."""
        for _ in range(3):
            response = await client.get(self.load_config["url"], timeout=1)
            if response.status_code != 200 or response.json().get("version") != "v1":
                raise RuntimeError("Перед опытом v1 не отвечает.")
        for _ in range(75):
            try:
                metrics = await snapshot(client, self.cluster.api, self.config["namespace"])
                if metrics["running_pods"] == metrics["ready_pods"] == metrics["measured_pods"] == 1:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)
        raise RuntimeError("Не появились метрики готовой копии v1.")

    async def trial(self, strategy, number, client):
        """Один опыт: нагрузка, измерения и обновление идут одновременно."""
        name = f"{strategy}-{number:02d}-attempt-01"
        folder = self.folder / name
        folder.mkdir()
        info = {"name": name, "strategy": strategy, "repeat": number,
                "attempt": 1, "directory": name, "valid": False, "reason": "выполняется"}
        self.session["trials"].append(info)
        self.save()
        try:
            await self.cluster.setup(strategy)
            await self.check_v1(client)
            started, stop = asyncio.Event(), asyncio.Event()
            state = {}
            loop = asyncio.get_running_loop()
            with (folder / "events.csv").open("x", newline="", buffering=1) as file:
                events = csv.writer(file)
                events.writerow(["timestamp", "elapsed_seconds", "event", "detail"])

                def event(label, detail=""):
                    events.writerow([now(), round(loop.time() - state["origin"], 6), label, detail])

                def begin(origin, wall, output):
                    state.update(origin=origin, output=output)
                    event("load_started")
                    started.set()

                async def monitor():
                    await started.wait()
                    if "origin" not in state:
                        raise RuntimeError("Генератор не запустился.")
                    await collect(client, self.cluster.api, self.config["namespace"],
                                  folder / "resources.csv", state["origin"],
                                  self.config["resource_sample_seconds"], stop)

                async def update():
                    await started.wait()
                    if "origin" not in state:
                        raise RuntimeError("Генератор не запустился.")
                    if strategy == "baseline":
                        return
                    await asyncio.sleep(max(0, state["origin"] + self.config["update_after_seconds"] - loop.time()))
                    event("update_requested", strategy)
                    if strategy == "recreate":
                        await self.cluster.kubectl("-n", self.config["namespace"], "set", "image",
                                                   "deployment/coursework-app", "app=coursework-app:v2")
                        event("v2_image_applied")
                        await self.cluster.ready("coursework-app")
                        event("v2_ready")
                    else:
                        await self.cluster.kubectl("apply", "-f", ROOT / "k8s/blue-green/green.yaml")
                        event("green_created")
                        await self.cluster.ready("coursework-green")
                        event("green_ready")
                        await self.cluster.select("green")
                        event("service_switched", "green")
                        await asyncio.sleep(self.config["old_version_grace_seconds"])
                        await self.cluster.kubectl("-n", self.config["namespace"], "delete",
                                                   "deployment", "coursework-blue",
                                                   "--wait=true", "--timeout=90s")
                        event("blue_deleted")
                    event("update_complete")

                async def load():
                    try:
                        output = await generate(self.load_config, on_started=begin)
                        event("load_finished")
                        return output
                    finally:
                        stop.set()
                        started.set()

                async with asyncio.TaskGroup() as tasks:
                    result = tasks.create_task(load())
                    tasks.create_task(monitor())
                    tasks.create_task(update())
            shutil.copyfile(result.result(), folder / "requests.csv")
            info["load_csv"] = str(result.result())
            self.validate(info, folder)
            self.save()
            summary = summarize(info, self.folder)
            print(f"{name}: ошибок {summary['failed']}, пропусков {summary['skipped']}", flush=True)
        except BaseException:
            if ("state" in locals() and state.get("output") and state["output"].exists()
                    and (folder / "events.csv").exists()
                    and (folder / "resources.csv").exists()
                    and not (folder / "requests.csv").exists()):
                shutil.copyfile(state["output"], folder / "requests.csv")
            if info["reason"] == "выполняется":
                info["reason"] = traceback.format_exc()
            self.save()
            raise

    def validate(self, info, folder):
        """Сохранить попытку, но не считать неполные данные валидными."""
        rows = read_csv(folder / "requests.csv")
        expected = self.load_config["requests_per_second"] * self.load_config["duration_seconds"]
        ok = [r for r in rows if r["http_status"] == "200" and not r["error"]]
        versions = {r["version"] for r in ok}
        resources = read_csv(folder / "resources.csv")
        reasons = []
        if len(rows) != expected or any(not r["started_at"] for r in rows):
            reasons.append("неполный CSV или пропуски генератора")
        if info["strategy"] == "baseline":
            if len(ok) != expected or versions != {"v1"}:
                reasons.append("контрольный прогон не полностью успешен на v1")
        elif not {"v1", "v2"} <= versions or any(
            r["version"] != "v2" for r in sorted(ok, key=lambda r: r["started_at"])[-10:]
        ):
            reasons.append("не подтверждён устойчивый переход с v1 на v2")
        if not any(r["complete"] == "True" and not r["error"] for r in resources):
            reasons.append("нет полных отсчётов ресурсов")
        info.update(valid=not reasons, reason="; ".join(reasons))
        if reasons:
            raise RuntimeError(f"{info['name']}: {'; '.join(reasons)}. Серия остановлена.")

    async def run(self):
        try:
            url, environment = await self.cluster.prepare()
            self.load_config["url"] = url
            self.session["environment"] = environment
            (self.folder / "load-config.yaml").write_text(yaml.safe_dump(self.load_config, allow_unicode=True))
            (self.folder / "experiment-config.yaml").write_text(yaml.safe_dump(self.config, allow_unicode=True))
            self.save()
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                await self.trial("baseline", 0, client)
                for number in range(1, self.config["repeats"] + 1):
                    await self.trial("recreate", number, client)
                    await self.trial("blue-green", number, client)
            self.session["status"] = "completed"
        except BaseException:
            self.session["status"] = "failed"
            self.session["error"] = traceback.format_exc()
            raise
        finally:
            try:
                self.session["restoration"] = await self.cluster.restore()
            except Exception:
                self.session["status"] = "failed"
                self.session["restoration"] = "Восстановление не удалось:\n" + traceback.format_exc()
            await self.cluster.close()
            self.session["finished_at"] = now()
            self.save()
            print(f"Данные: {self.folder}\nОтчёт: {ROOT / 'RESULTS.md'}", flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 1:
        raise SystemExit("Запуск: uv run python experiments/run.py (без аргументов).")
    asyncio.run(Experiment().run())
