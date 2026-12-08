import argparse
import asyncio
import csv
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import yaml

from report import print_report


async def generate(config, *, on_started=None):
    rate = config["requests_per_second"]
    total = rate * config["duration_seconds"]
    limit = config["max_in_flight"]
    timeout = config["timeout_seconds"]
    filename = datetime.now(timezone.utc).strftime(
        "expirement-%Y-%m-%d_%H-%M-%S-%fZ.csv"
    )
    output = Path(__file__).resolve().parent / filename
    active = 0

    # Новое соединение на запрос: старое не должно удерживать трафик на blue
    # после переключения Service на green.
    limits = httpx.Limits(max_connections=limit, max_keepalive_connections=0)
    async with httpx.AsyncClient(
        timeout=timeout, limits=limits, trust_env=False
    ) as client:
        with output.open("x", newline="", encoding="utf-8", buffering=1) as file:
            writer = csv.writer(file)
            writer.writerow([
                "request_id", "planned_at", "started_at", "finished_at",
                "latency_ms", "dispatch_delay_ms", "http_status", "version", "error",
            ])
            loop = asyncio.get_running_loop()
            origin = loop.time()
            wall_origin = datetime.now(timezone.utc)

            def timestamp(moment):
                if moment is None:
                    return ""
                return (wall_origin + timedelta(seconds=moment - origin)).isoformat(
                    timespec="milliseconds"
                )

            def record(number, planned, started=None, finished=None,
                       status="", version="", error=""):
                writer.writerow([
                    number, timestamp(planned), timestamp(started), timestamp(finished),
                    round((finished - started) * 1000, 3) if started is not None else "",
                    round((started - planned) * 1000, 3) if started is not None else "",
                    status, version, error,
                ])

            async def request(number, planned):
                nonlocal active
                started = loop.time()
                status, version, error = "", "", ""
                try:
                    # Ограничиваем полное время запроса, а не только отдельные фазы.
                    async with asyncio.timeout(timeout):
                        response = await client.get(config["url"])
                    status = response.status_code
                    if status != 200:
                        error = f"http_{status}"
                    try:
                        version = response.json().get("version", "")
                    except (ValueError, AttributeError):
                        error = error or "invalid_json"
                except (TimeoutError, httpx.TimeoutException):
                    error = "timeout"
                except httpx.RequestError as exc:
                    error = f"{type(exc).__name__}: {exc}"
                finally:
                    active -= 1
                record(number, planned, started, loop.time(), status, version, error)

            print(f"Цель: {config['url']}")
            print(f"Нагрузка: {rate} запросов/с, {config['duration_seconds']} с")
            print(f"CSV: {output}", flush=True)
            if on_started is not None:
                on_started(origin, wall_origin, output)
            # При выходе TaskGroup дождётся запросов, прежде чем закроется CSV.
            async with asyncio.TaskGroup() as tasks:
                for number in range(1, total + 1):
                    planned = origin + (number - 1) / rate
                    await asyncio.sleep(max(0, planned - loop.time()))
                    if loop.time() - planned >= 1 / rate:
                        record(number, planned, error="generator_late")
                    elif active >= limit:
                        record(number, planned, error="generator_overload")
                    else:
                        active += 1
                        tasks.create_task(request(number, planned))

    print_report(output)
    return output


def main():
    parser = argparse.ArgumentParser(description="Постоянная HTTP-нагрузка с записью CSV.")
    parser.add_argument(
        "--config", type=Path, default=Path(__file__).with_name("config.yaml")
    )
    args = parser.parse_args()
    try:
        config = yaml.safe_load(args.config.read_text(encoding="utf-8"))
        if not isinstance(config, dict):
            raise ValueError("Конфиг должен содержать YAML-словарь настроек")
        for key in ("requests_per_second", "duration_seconds", "max_in_flight"):
            if type(config.get(key)) is not int or config[key] <= 0:
                raise ValueError(f"{key} должен быть положительным целым числом")
        timeout = config.get("timeout_seconds")
        if (type(timeout) not in (int, float)
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout_seconds должен быть положительным числом")
        url = httpx.URL(config["url"])
        if url.scheme not in ("http", "https") or not url.host:
            raise ValueError("url должен содержать http:// или https:// и адрес")
    except (OSError, ValueError, KeyError, TypeError, httpx.InvalidURL, yaml.YAMLError) as exc:
        parser.error(str(exc))
    try:
        asyncio.run(generate(config))
    except KeyboardInterrupt:
        print("\nТест прерван. CSV содержит только уже записанные результаты.")


if __name__ == "__main__":
    main()
