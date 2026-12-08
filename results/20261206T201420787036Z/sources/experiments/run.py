import argparse
import asyncio
import csv
import hashlib
import json
import os
import platform
import re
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
from resources import collect, snapshot


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Experiment:
    def __init__(self, config, load_config, smoke=False, resume=None):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        previous = json.loads(Path(resume).read_text()) if resume else None
        if previous:
            config, load_config = previous["config"], previous["load_config"]
        self.config = config
        self.load_config = load_config
        self.context = config["context"]
        self.namespace = config["namespace"]
        self.directory = (
            Path(resume).resolve().parent if resume
            else ROOT / "results" / (("smoke-" if smoke else "") + stamp)
        )
        self.directory.mkdir(parents=True, exist_ok=bool(resume))
        self.session_file = self.directory / "session.json"
        self.session = previous or {
            "started_at": now(), "status": "running", "mode": "smoke" if smoke else "full",
            "config": config, "load_config": load_config, "trials": [],
        }
        self.capture_directory = self.directory
        if resume:
            self.session.setdefault("interruptions", []).append({
                key: self.session.get(key) for key in ("status", "finished_at", "error", "restoration")
            })
            self.session.pop("error", None)
            self.session.pop("finished_at", None)
            self.session["status"] = "running"
            self.session["restoration"] = "Серия продолжена; исходная конфигурация будет восстановлена после завершения."
            self.capture_directory = self.directory / "resumes" / stamp
            self.capture_directory.mkdir(parents=True)
            self.session.setdefault("resumptions", []).append({
                "at": now(), "directory": str(self.capture_directory.relative_to(ROOT)),
            })
        self.original_deployment = self.original_service = None
        self.proxy = None
        self.touched = False

    def save(self):
        self.session_file.write_text(json.dumps(self.session, ensure_ascii=False, indent=2))
        write_report(self.session_file)

    async def execute(self, *args, data=None, timeout=100, allow_failure=False):
        started = now()
        process = await asyncio.create_subprocess_exec(
            *map(str, args), stdin=asyncio.subprocess.PIPE if data is not None else None,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(data.encode() if data is not None else None), timeout
            )
        except BaseException as exc:
            if process.returncode is None:
                process.kill()
            await process.communicate()
            with (self.directory / "commands.jsonl").open("a") as file:
                file.write(json.dumps({
                    "started_at": started, "finished_at": now(),
                    "args": list(map(str, args)), "returncode": process.returncode,
                    "error": f"{type(exc).__name__}: {exc}",
                }, ensure_ascii=False) + "\n")
            raise
        stdout, stderr = stdout.decode(), stderr.decode()
        with (self.directory / "commands.jsonl").open("a") as file:
            file.write(json.dumps({
                "started_at": started, "finished_at": now(), "args": list(map(str, args)),
                "returncode": process.returncode, "stdout": stdout, "stderr": stderr,
            }, ensure_ascii=False) + "\n")
        if process.returncode and not allow_failure:
            raise RuntimeError(f"{' '.join(map(str, args))}\n{stderr[-3000:]}\n{stdout[-1000:]}")
        return stdout

    async def k(self, *args, **kwargs):
        request_timeout = "100s" if "rollout" in args or "delete" in args else "15s"
        return await self.execute(
            "kubectl", "--context", self.context, f"--request-timeout={request_timeout}",
            *args, **kwargs,
        )

    async def select(self, color=None):
        selector = {"app": "coursework-app"}
        if color:
            selector["color"] = color
        await self.k(
            "-n", self.namespace, "patch", "service", "coursework-app", "--type=json",
            "-p", json.dumps([{"op": "replace", "path": "/spec/selector", "value": selector}]),
        )

    async def remove_deployments(self, *names):
        await self.k(
            "-n", self.namespace, "delete", "deployment", *names,
            "--ignore-not-found=true", "--wait=true", "--timeout=90s",
        )

    async def ready(self, name):
        await self.k(
            "-n", self.namespace, "rollout", "status", f"deployment/{name}", "--timeout=60s",
            timeout=70,
        )

    async def preflight(self):
        if self.namespace != "coursework":
            raise ValueError("Манифесты этого стенда используют namespace coursework.")
        if self.load_config["duration_seconds"] <= self.config["update_after_seconds"] + self.config["old_version_grace_seconds"] + 3:
            raise ValueError("После обновления должно оставаться время для проверки v2.")
        self.original_deployment = json.loads(await self.k(
            "-n", self.namespace, "get", "deployment", "coursework-app", "-o", "json",
        ))
        self.original_service = json.loads(await self.k(
            "-n", self.namespace, "get", "service", "coursework-app", "-o", "json",
        ))
        if self.original_deployment["spec"]["template"]["metadata"]["labels"].get("app") != "coursework-app":
            raise ValueError("У существующего Deployment неожиданные метки; изменять его небезопасно.")
        if self.original_deployment["spec"]["replicas"] != 1:
            raise ValueError("Для этой серии нужна одна исходная копия приложения.")
        for name in ("coursework-blue", "coursework-green"):
            existing = await self.k("-n", self.namespace, "get", "deployment", name, "--ignore-not-found", "-o", "name")
            if existing.strip():
                raise ValueError(f"{name} уже существует: не буду удалять чужую конфигурацию.")
        capture = self.capture_directory
        (capture / "original-deployment.json").write_text(json.dumps(self.original_deployment, indent=2))
        (capture / "original-service.json").write_text(json.dumps(self.original_service, indent=2))
        if capture != self.directory:
            self.original_deployment = json.loads((self.directory / "original-deployment.json").read_text())
            self.original_service = json.loads((self.directory / "original-service.json").read_text())
        self.load_config["url"] = (
            "http://" + (await self.execute("minikube", "-p", self.config["profile"], "ip")).strip()
            + ":30080/health"
        )
        nodes = json.loads(await self.k("get", "nodes", "-o", "json"))["items"]
        if len(nodes) != 1:
            raise ValueError("Методика этой серии рассчитана на одну ноду.")
        node = nodes[0]
        meminfo = dict(line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())
        environment = {
            "host": f"{platform.node()}, {platform.platform()}, CPU logical={os.cpu_count()}",
            "kubernetes": node["status"]["nodeInfo"]["kubeletVersion"],
            "runtime": node["status"]["nodeInfo"]["containerRuntimeVersion"],
            "minikube": (await self.execute("minikube", "version", "--short")).strip(),
            "available_memory_gib": round(int(meminfo["MemAvailable"].split()[0]) / 1024**2, 2),
            "swap_free_mib": round(int(meminfo["SwapFree"].split()[0]) / 1024, 2),
            "node": node,
            "images": json.loads(await self.execute("docker", "image", "inspect", "coursework-app:v1", "coursework-app:v2")),
        }
        source_paths = [
            *ROOT.glob("test-app-v*/*.py"), *ROOT.glob("test-app-v*/Dockerfile"),
            ROOT / "pyproject.toml", ROOT / "uv.lock", *ROOT.glob("load/*.py"),
            *ROOT.glob("experiments/*.py"), *ROOT.glob("k8s/**/*.yaml"),
            ROOT / "experiments/metrics-server-patch.yaml",
        ]
        hashes = {
            str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in source_paths
        }
        if capture == self.directory:
            self.session["environment"] = environment
            self.session["sha256"] = hashes
        else:
            unchanged = (
                "test-app-", "load/", "k8s/", "pyproject.toml", "uv.lock",
            )
            for path, digest in self.session["sha256"].items():
                if path.startswith(unchanged) and hashes.get(path) != digest:
                    raise ValueError(f"После прерывания изменились условия эксперимента: {path}")
            old_images = {image["Id"] for image in self.session["environment"]["images"]}
            if old_images != {image["Id"] for image in environment["images"]}:
                raise ValueError("После прерывания изменились Docker-образы.")
            self.session["resumptions"][-1].update(environment=environment, sha256=hashes)
            (capture / "metadata.json").write_text(json.dumps(
                self.session["resumptions"][-1], ensure_ascii=False, indent=2
            ))
        if self.session["mode"] == "full":
            self.session["diagnostics"] = [
                str(path.relative_to(ROOT))
                for path in sorted((ROOT / "results").glob("smoke-*/session.json"))
            ]
        for path in source_paths:
            destination = capture / "sources" / path.relative_to(ROOT)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)
        (capture / "load-config.yaml").write_text(yaml.safe_dump(self.load_config, allow_unicode=True))
        (capture / "experiment-config.yaml").write_text(yaml.safe_dump(self.config, allow_unicode=True))
        await self.k(
            "-n", "kube-system", "patch", "deployment", "metrics-server",
            "--type=strategic", "--patch-file", ROOT / "experiments/metrics-server-patch.yaml",
        )
        await self.k("-n", "kube-system", "rollout", "status", "deployment/metrics-server", "--timeout=120s", timeout=130)
        metrics = json.loads(await self.k("-n", "kube-system", "get", "deployment", "metrics-server", "-o", "json"))
        environment["metrics_server_args"] = metrics["spec"]["template"]["spec"]["containers"][0]["args"]
        self.proxy = await asyncio.create_subprocess_exec(
            "kubectl", "--context", self.context, "proxy", "--address=127.0.0.1", "--port=0",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        line = (await asyncio.wait_for(self.proxy.stdout.readline(), 15)).decode()
        match = re.search(r"127\.0\.0\.1:(\d+)", line)
        if not match:
            raise RuntimeError(f"kubectl proxy не запустился: {line}")
        self.api = f"http://127.0.0.1:{match.group(1)}"
        self.save()

    async def wait_for_metrics(self, client):
        deadline = asyncio.get_running_loop().time() + 75
        while asyncio.get_running_loop().time() < deadline:
            try:
                value = await snapshot(client, self.api, self.namespace)
                if value["running_pods"] == value["ready_pods"] == value["measured_pods"] == 1:
                    return
            except httpx.HTTPError:
                pass
            await asyncio.sleep(1)
        raise RuntimeError("Не появились метрики единственного готового Pod.")

    async def warm_up(self, client):
        deadline = asyncio.get_running_loop().time() + 20
        consecutive = 0
        while asyncio.get_running_loop().time() < deadline:
            try:
                response = await client.get(self.load_config["url"], timeout=1)
                if response.status_code == 200 and response.json().get("version") == "v1":
                    consecutive += 1
                    if consecutive == 3:
                        return
                else:
                    consecutive = 0
            except (httpx.HTTPError, ValueError):
                consecutive = 0
            await asyncio.sleep(.2)
        raise RuntimeError("Перед экспериментом не подтверждён стабильный ответ v1.")

    async def setup(self, strategy, client):
        self.touched = True
        await self.remove_deployments("coursework-app", "coursework-blue", "coursework-green")
        if strategy == "blue-green":
            await self.k("apply", "-f", ROOT / "k8s/blue-green/blue.yaml")
            await self.k("apply", "-f", ROOT / "k8s/blue-green/service.yaml")
            await self.select("blue")
            await self.ready("coursework-blue")
        else:
            await self.k("apply", "-f", ROOT / "k8s/deployment.yaml")
            await self.k("apply", "-f", ROOT / "k8s/service.yaml")
            await self.select()
            await self.ready("coursework-app")
        await self.warm_up(client)
        await self.wait_for_metrics(client)

    async def save_logs(self, folder, name, suffix):
        try:
            text = await self.execute(
                "kubectl", "--context", self.context, "--request-timeout=3s",
                "-n", self.namespace, "logs", f"deployment/{name}",
                "--timestamps=true", "--pod-running-timeout=3s",
                allow_failure=True, timeout=5,
            )
        except Exception as exc:
            text = f"Логи не получены (измерения запросов от этого не зависят): {type(exc).__name__}: {exc}\n"
        (folder / f"{suffix}.log").write_text(text)

    async def trial(self, strategy, repeat, attempt, client):
        name = f"{strategy}-{repeat:02d}-attempt-{attempt:02d}"
        folder = self.directory / name
        folder.mkdir()
        info = {
            "name": name, "strategy": strategy, "repeat": repeat, "attempt": attempt,
            "directory": name, "valid": False, "reason": "выполняется",
        }
        self.session["trials"].append(info)
        self.save()
        print(f"\n===== {name} =====", flush=True)
        try:
            await self.setup(strategy, client)
        except Exception:
            info["reason"] = "Ошибка подготовки стенда:\n" + traceback.format_exc()
            self.save()
            raise
        await self.save_logs(
            folder, "coursework-blue" if strategy == "blue-green" else "coursework-app",
            "v1-before-load",
        )
        started = asyncio.Event()
        stop = asyncio.Event()
        state = {}
        loop = asyncio.get_running_loop()
        with (folder / "events.csv").open("x", newline="", buffering=1) as file:
            writer = csv.writer(file)
            writer.writerow(["timestamp", "elapsed_seconds", "event", "detail"])
            def event(label, detail=""):
                elapsed = loop.time() - state["origin"] if "origin" in state else 0
                writer.writerow([now(), round(elapsed, 6), label, detail])
            def begin(origin, wall, output):
                state.update(origin=origin, wall=wall, output=output)
                event("load_started")
                started.set()
            async def monitor():
                await started.wait()
                await collect(
                    client, self.api, self.namespace, folder / "resources.csv",
                    state["origin"], self.config["resource_sample_seconds"], stop,
                )
            async def update():
                await started.wait()
                if strategy == "baseline":
                    return
                await asyncio.sleep(max(0, state["origin"] + self.config["update_after_seconds"] - loop.time()))
                event("update_requested", strategy)
                if strategy == "recreate":
                    await self.k("-n", self.namespace, "set", "image", "deployment/coursework-app", "app=coursework-app:v2")
                    event("v2_image_applied")
                    await self.ready("coursework-app")
                    event("v2_ready")
                else:
                    await self.k("apply", "-f", ROOT / "k8s/blue-green/green.yaml")
                    event("green_created")
                    await self.ready("coursework-green")
                    event("green_ready")
                    await self.select("green")
                    event("service_switched", "green")
                    await asyncio.sleep(self.config["old_version_grace_seconds"])
                    await self.remove_deployments("coursework-blue")
                    event("blue_deleted")
                event("update_complete")
            try:
                async with asyncio.TaskGroup() as group:
                    load = group.create_task(generate(self.load_config, on_started=begin))
                    def load_done(task):
                        stop.set()
                        event("load_cancelled" if task.cancelled() else "load_finished")
                    load.add_done_callback(load_done)
                    group.create_task(monitor())
                    group.create_task(update())
                output = load.result()
                shutil.copyfile(output, folder / "requests.csv")
                info["load_csv"] = str(output.relative_to(ROOT))
                rows = read_csv(folder / "requests.csv")
                expected = self.load_config["requests_per_second"] * self.load_config["duration_seconds"]
                skipped = sum(not r["started_at"] for r in rows)
                ok = [r for r in rows if r["http_status"] == "200" and not r["error"]]
                reasons = []
                if len(rows) != expected:
                    reasons.append(f"CSV содержит {len(rows)} строк вместо {expected}")
                if skipped:
                    reasons.append(f"пропусков генератора: {skipped}")
                if strategy == "baseline":
                    if len(ok) != expected or any(r["version"] != "v1" for r in ok):
                        reasons.append("контрольный прогон не полностью успешен на v1")
                elif not any(r["version"] == "v1" for r in ok) or not any(r["version"] == "v2" for r in ok):
                    reasons.append("не подтверждены ответы обеих версий")
                elif any(r["version"] != "v2" for r in sorted(ok, key=lambda r: r["started_at"])[-10:]):
                    reasons.append("к концу нагрузки не установился стабильный ответ v2")
                resources = read_csv(folder / "resources.csv")
                if not any(r["complete"] == "True" and not r["error"] for r in resources):
                    reasons.append("нет полных отсчётов ресурсов")
                info.update(valid=not reasons, reason="; ".join(reasons))
            except Exception:
                event("trial_error")
                info["reason"] = traceback.format_exc()
                if "output" in state and state["output"].exists():
                    shutil.copyfile(state["output"], folder / "requests.csv")
                raise
            finally:
                stop.set()
                final = "coursework-green" if strategy == "blue-green" else "coursework-app"
                await self.save_logs(folder, final, "after-test")
                try:
                    events = await self.k(
                        "-n", self.namespace, "get", "events", "-o", "json",
                        allow_failure=True, timeout=20,
                    )
                except Exception as exc:
                    events = json.dumps({"error": f"{type(exc).__name__}: {exc}"})
                (folder / "kubernetes-events.json").write_text(events)
        self.save()
        result = summarize(info, self.directory)
        print(
            f"Итог {name}: valid={info['valid']}, errors={result.get('failed')}, "
            f"skipped={result.get('skipped')}, outage_estimate={result.get('outage_estimate_s')}",
            flush=True,
        )
        return info["valid"]

    async def repeat(self, strategy, number, client):
        previous = [
            trial for trial in self.session["trials"]
            if trial["strategy"] == strategy and trial["repeat"] == number
        ]
        if any(trial["valid"] for trial in previous):
            print(f"{strategy}, повтор {number}: валидный CSV уже сохранён, пропускаю.", flush=True)
            return
        first = max((trial["attempt"] for trial in previous), default=0) + 1
        for attempt in range(first, self.config["max_attempts"] + 1):
            try:
                valid = await self.trial(strategy, number, attempt, client)
            except Exception:
                self.save()
                valid = False
                print(traceback.format_exc(), flush=True)
            if valid:
                return
            print("Попытка исключена из сравнения; выполняется повтор.", flush=True)
        raise RuntimeError(f"{strategy}, повтор {number}: исчерпаны попытки получить валидный прогон")

    async def restore(self):
        if not self.touched:
            self.session["restoration"] = "Исходная конфигурация приложений не изменялась."
            return
        deployment = {
            "apiVersion": self.original_deployment["apiVersion"],
            "kind": "Deployment",
            "metadata": {
                key: value for key, value in self.original_deployment["metadata"].items()
                if key in ("name", "namespace", "labels", "annotations")
            },
            "spec": self.original_deployment["spec"],
        }
        await self.k("apply", "-f", "-", data=json.dumps(deployment))
        await self.ready("coursework-app")
        await self.k(
            "-n", self.namespace, "patch", "service", "coursework-app", "--type=json",
            "-p", json.dumps([{
                "op": "replace", "path": "/spec/selector",
                "value": self.original_service["spec"]["selector"],
            }]),
        )
        await self.remove_deployments("coursework-blue", "coursework-green")
        self.session["restoration"] = (
            "Исходные spec Deployment coursework-app и селектор Service восстановлены; "
            "временные coursework-blue/coursework-green удалены. Metrics Server оставлен включённым. "
            "CSV и исходники экспериментов сохранены."
        )

    async def run(self):
        try:
            await self.preflight()
            async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
                await self.repeat("baseline", len(self.session.get("resumptions", [])), client)
                for number in range(1, self.config["repeats"] + 1):
                    for strategy in ("recreate", "blue-green"):
                        await self.repeat(strategy, number, client)
            self.session["status"] = "completed"
        except BaseException:
            self.session["status"] = "failed"
            self.session["error"] = traceback.format_exc()
            raise
        finally:
            for attempt in range(3):
                try:
                    await self.restore()
                    break
                except Exception:
                    self.session["restoration"] = "ВОССТАНОВЛЕНИЕ НЕ ЗАВЕРШЕНО:\n" + traceback.format_exc()
                    if attempt == 2:
                        self.session["status"] = "failed"
                    else:
                        await asyncio.sleep(2)
            if self.proxy and self.proxy.returncode is None:
                self.proxy.terminate()
                await self.proxy.wait()
            self.session["finished_at"] = now()
            self.save()
            print(f"\nАртефакты: {self.directory}\nОтчёт: {ROOT / 'RESULTS.md'}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Сравнение Recreate и Blue-Green под постоянной нагрузкой.")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.yaml"))
    parser.add_argument("--smoke", action="store_true", help="Короткая проверка автоматизации, не основная серия.")
    parser.add_argument("--resume", type=Path, help="Продолжить сохранённую серию, не повторяя валидные опыты.")
    args = parser.parse_args()
    config = yaml.safe_load(args.config.read_text())
    load_config = yaml.safe_load((ROOT / "load/config.yaml").read_text())
    if args.smoke:
        config.update(repeats=1, update_after_seconds=5, old_version_grace_seconds=2, max_attempts=1)
        load_config["duration_seconds"] = 45
    experiment = Experiment(config, load_config, args.smoke, args.resume)
    asyncio.run(experiment.run())


if __name__ == "__main__":
    main()
