"""Подготовка Minikube и две операции над Deployment/Service."""

import asyncio
import json
import platform
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Cluster:
    def __init__(self, config, folder):
        self.config = config
        self.folder = folder
        self.namespace = config["namespace"]
        self.original_deployment = self.original_service = None
        self.proxy = None
        self.changed = False

    async def command(self, *args, data=None, timeout=100):
        result = await asyncio.to_thread(
            subprocess.run, list(map(str, args)),
            input=data, text=True, capture_output=True, timeout=timeout,
        )
        if result.returncode:
            raise RuntimeError(f"{' '.join(map(str, args))}\n{result.stderr[-1500:]}")
        return result.stdout

    async def kubectl(self, *args, timeout=100, data=None):
        request_timeout = "100s" if "rollout" in args or "delete" in args else "15s"
        return await self.command(
            "kubectl", "--context", self.config["context"],
            f"--request-timeout={request_timeout}", *args, timeout=timeout, data=data,
        )

    async def ready(self, name):
        await self.kubectl("-n", self.namespace, "rollout", "status",
                           f"deployment/{name}", "--timeout=60s", timeout=70)

    async def select(self, color=None):
        selector = {"app": "coursework-app"}
        if color:
            selector["color"] = color
        await self.kubectl("-n", self.namespace, "patch", "service", "coursework-app",
                           "--type=json", "-p", json.dumps([{
                               "op": "replace", "path": "/spec/selector", "value": selector,
                           }]))

    async def prepare(self):
        if self.namespace != "coursework":
            raise ValueError("Манифесты рассчитаны на namespace coursework.")
        self.original_deployment = json.loads(await self.kubectl(
            "-n", self.namespace, "get", "deployment", "coursework-app", "-o", "json"))
        self.original_service = json.loads(await self.kubectl(
            "-n", self.namespace, "get", "service", "coursework-app", "-o", "json"))
        if self.original_deployment["spec"]["replicas"] != 1:
            raise ValueError("Перед серией должна работать одна копия приложения.")
        template = self.original_deployment["spec"]["template"]
        if (template["metadata"]["labels"].get("app") != "coursework-app"
                or template["spec"]["containers"][0]["image"] != "coursework-app:v1"):
            raise ValueError("Перед серией нужен исходный Deployment с образом v1.")
        for name in ("coursework-blue", "coursework-green"):
            found = await self.kubectl("-n", self.namespace, "get", "deployment",
                                       name, "--ignore-not-found", "-o", "name")
            if found.strip():
                raise ValueError(f"{name} уже существует; чужой Deployment не удаляем.")
        (self.folder / "original-deployment.json").write_text(
            json.dumps(self.original_deployment, indent=2))
        (self.folder / "original-service.json").write_text(
            json.dumps(self.original_service, indent=2))
        ip = (await self.command("minikube", "-p", self.config["profile"], "ip")).strip()
        nodes = json.loads(await self.kubectl("get", "nodes", "-o", "json"))["items"]
        if len(nodes) != 1:
            raise ValueError("Эксперимент рассчитан на одну ноду.")
        node = nodes[0]["status"]["nodeInfo"]
        environment = {
            "host": platform.platform(),
            "kubernetes": node["kubeletVersion"],
            "runtime": node["containerRuntimeVersion"],
            "minikube": (await self.command("minikube", "version", "--short")).strip(),
        }
        await self.kubectl("-n", "kube-system", "patch", "deployment", "metrics-server",
                           "--type=strategic", "--patch-file",
                           ROOT / "experiments/metrics-server-patch.yaml")
        await self.kubectl("-n", "kube-system", "rollout", "status",
                           "deployment/metrics-server", "--timeout=120s", timeout=130)
        self.proxy = await asyncio.create_subprocess_exec(
            "kubectl", "--context", self.config["context"], "proxy",
            "--address=127.0.0.1", "--port=0",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        line = (await asyncio.wait_for(self.proxy.stdout.readline(), 15)).decode()
        match = re.search(r"127\.0\.0\.1:(\d+)", line)
        if not match:
            raise RuntimeError(f"kubectl proxy не запустился: {line}")
        self.api = f"http://127.0.0.1:{match.group(1)}"
        return f"http://{ip}:30080/health", environment

    async def setup(self, strategy):
        self.changed = True
        await self.kubectl("-n", self.namespace, "delete", "deployment",
                           "coursework-app", "coursework-blue", "coursework-green",
                           "--ignore-not-found=true", "--wait=true", "--timeout=90s")
        if strategy == "blue-green":
            await self.kubectl("apply", "-f", ROOT / "k8s/blue-green/blue.yaml")
            await self.kubectl("apply", "-f", ROOT / "k8s/blue-green/service.yaml")
            await self.select("blue")
            await self.ready("coursework-blue")
        else:
            await self.kubectl("apply", "-f", ROOT / "k8s/deployment.yaml")
            await self.kubectl("apply", "-f", ROOT / "k8s/service.yaml")
            await self.select()
            await self.ready("coursework-app")

    async def restore(self):
        if not self.changed:
            return "Конфигурация приложения не изменялась."
        original = self.original_deployment
        deployment = {
            "apiVersion": original["apiVersion"], "kind": "Deployment",
            "metadata": {k: v for k, v in original["metadata"].items()
                         if k in ("name", "namespace", "labels", "annotations")},
            "spec": original["spec"],
        }
        await self.kubectl("apply", "-f", "-", data=json.dumps(deployment))
        await self.ready("coursework-app")
        await self.select_original()
        await self.kubectl("-n", self.namespace, "delete", "deployment",
                           "coursework-blue", "coursework-green",
                           "--ignore-not-found=true", "--wait=true")
        return "Исходные Deployment и Service восстановлены; временные копии удалены."

    async def select_original(self):
        await self.kubectl("-n", self.namespace, "patch", "service", "coursework-app",
                           "--type=json", "-p", json.dumps([{
                               "op": "replace", "path": "/spec/selector",
                               "value": self.original_service["spec"]["selector"],
                           }]))

    async def close(self):
        if self.proxy and self.proxy.returncode is None:
            self.proxy.terminate()
            await self.proxy.wait()
