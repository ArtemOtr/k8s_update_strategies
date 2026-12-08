import asyncio
import csv
import json
from datetime import datetime, timezone
from decimal import Decimal


def quantity(value):
    """Числовое значение Kubernetes quantity: cores для CPU, bytes для памяти."""
    suffixes = {
        "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4,
        "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1000, "M": 1000**2,
        "G": 1000**3, "T": 1000**4,
    }
    for suffix, factor in suffixes.items():
        if value.endswith(suffix):
            return float(Decimal(value[:-len(suffix)])) * factor
    return float(Decimal(value))


async def snapshot(client, base_url, namespace):
    selector = "?labelSelector=app%3Dcoursework-app"
    pods_response, metrics_response = await asyncio.gather(
        client.get(f"{base_url}/api/v1/namespaces/{namespace}/pods{selector}"),
        client.get(f"{base_url}/apis/metrics.k8s.io/v1beta1/namespaces/{namespace}/pods{selector}"),
    )
    pods_response.raise_for_status()
    metrics_response.raise_for_status()
    pods = {
        pod["metadata"]["name"]: pod
        for pod in pods_response.json()["items"]
        if pod["status"]["phase"] == "Running"
    }
    metrics = [
        item for item in metrics_response.json()["items"]
        if item["metadata"]["name"] in pods
    ]
    details = []
    now = datetime.now(timezone.utc)
    for item in metrics:
        stamp = item["timestamp"]
        age = (now - datetime.fromisoformat(stamp.replace("Z", "+00:00"))).total_seconds()
        details.append({
            "pod": item["metadata"]["name"],
            "cpu_millicores": sum(quantity(c["usage"]["cpu"]) * 1000 for c in item["containers"]),
            "memory_mib": sum(quantity(c["usage"]["memory"]) / 1024**2 for c in item["containers"]),
            "metric_timestamp": stamp,
            "metric_window": item["window"],
            "metric_age_seconds": age,
        })
    ready = sum(
        any(c["type"] == "Ready" and c["status"] == "True" for c in pod["status"].get("conditions", []))
        for pod in pods.values()
    )
    return {
        "running_pods": len(pods),
        "ready_pods": ready,
        "measured_pods": len(details),
        "complete": len(details) == len(pods),
        "cpu_millicores": round(sum(item["cpu_millicores"] for item in details), 3),
        "memory_mib": round(sum(item["memory_mib"] for item in details), 3),
        "max_metric_age_seconds": round(max((item["metric_age_seconds"] for item in details), default=0), 3),
        "pods_json": json.dumps(details, ensure_ascii=False),
    }


async def collect(client, base_url, namespace, output, origin, interval, stop):
    fields = [
        "sample_at", "elapsed_seconds", "running_pods", "ready_pods", "measured_pods",
        "complete", "cpu_millicores", "memory_mib", "max_metric_age_seconds",
        "pods_json", "error",
    ]
    loop = asyncio.get_running_loop()
    with output.open("x", newline="", encoding="utf-8", buffering=1) as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        while not stop.is_set():
            started = loop.time()
            row = {
                "sample_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "elapsed_seconds": round(started - origin, 3),
                "error": "",
            }
            try:
                row.update(await snapshot(client, base_url, namespace))
            except Exception as exc:
                row["error"] = f"{type(exc).__name__}: {exc}"
            writer.writerow(row)
            remaining = max(0, interval - (loop.time() - started))
            try:
                await asyncio.wait_for(stop.wait(), timeout=remaining)
            except TimeoutError:
                pass
