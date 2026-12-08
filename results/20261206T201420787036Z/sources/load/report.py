import argparse
import csv
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import mean, median


def table(title, headers, rows):
    rows = [[str(value) for value in row] for row in rows]
    widths = [max(len(row[i]) for row in [headers, *rows]) for i in range(len(headers))]
    border = "+" + "+".join("-" * (width + 2) for width in widths) + "+"
    print(f"\n{title}\n{border}")
    for index, row in enumerate([headers, *rows]):
        print("| " + " | ".join(value.ljust(width) for value, width in zip(row, widths)) + " |")
        if index == 0:
            print(border)
    print(border)


def percentile(values, fraction):
    values = sorted(values)
    position = (len(values) - 1) * fraction
    left = int(position)
    right = min(left + 1, len(values) - 1)
    return values[left] + (values[right] - values[left]) * (position - left)


def successful(row):
    return row["http_status"] == "200" and not row["error"]


def error_intervals(sent):
    """Серии ошибок по времени запуска проб, а не точные интервалы простоя."""
    intervals = []
    current = []
    for row in sent:
        if not successful(row):
            current.append(row)
        elif current:
            intervals.append((current, row["started_at"], True))
            current = []
    if current:
        end = max(row["finished_at"] for row in current)
        intervals.append((current, end, False))
    return intervals


def print_report(path):
    path = Path(path)
    with path.open(newline="", encoding="utf-8") as file:
        reader = csv.DictReader(file)
        required = {
            "request_id", "planned_at", "started_at", "finished_at",
            "latency_ms", "dispatch_delay_ms", "http_status", "version", "error",
        }
        if not required.issubset(reader.fieldnames or []):
            raise ValueError("В CSV нет нужных колонок генератора")
        rows = list(reader)
    if not rows:
        print(f"\nCSV пока не содержит результатов: {path}")
        return

    sent = sorted(
        (row for row in rows if row["started_at"]),
        key=lambda row: row["started_at"],
    )
    ok = [row for row in sent if successful(row)]
    failed = [row for row in sent if not successful(row)]
    skipped = [row for row in rows if not row["started_at"]]
    latencies = [float(row["latency_ms"]) for row in ok]
    delays = [float(row["dispatch_delay_ms"]) for row in sent]
    planned = sorted(datetime.fromisoformat(row["planned_at"]) for row in rows)
    steps = [(b - a).total_seconds() for a, b in zip(planned, planned[1:]) if b > a]
    plan_seconds = (planned[-1] - planned[0]).total_seconds() + median(steps) if steps else 0
    intervals = error_intervals(sent)
    interval_seconds = [
        (datetime.fromisoformat(end) - datetime.fromisoformat(group[0]["started_at"])).total_seconds()
        for group, end, _ in intervals
    ]

    def milliseconds(value):
        return f"{value:.2f}" if value is not None else "—"

    print(f"\nОТЧЁТ: {path.name}")
    print(f"Начало плана: {planned[0].isoformat()} (время UTC)")
    table("ОБЩИЕ МЕТРИКИ", ["Показатель", "Значение"], [
        ["Запланировано, запросов", len(rows)],
        ["Отправлено, запросов", len(sent)],
        ["Успешно (HTTP 200 + JSON)", len(ok)],
        ["Ошибок запросов", len(failed)],
        ["Не отправлено генератором", len(skipped)],
        ["Успешных среди отправленных", f"{len(ok) / len(sent) * 100:.2f}%" if sent else "—"],
        ["Длительность плана, с", f"{plan_seconds:.2f}" if plan_seconds else "—"],
        ["Фактическая частота отправки, запросов/с", f"{len(sent) / plan_seconds:.2f}" if plan_seconds else "—"],
        ["Средний ответ (успешные), мс", milliseconds(mean(latencies) if latencies else None)],
        ["p95 ответов (успешные), мс", milliseconds(percentile(latencies, 0.95) if latencies else None)],
        ["Максимальный ответ (успешные), мс", milliseconds(max(latencies) if latencies else None)],
        ["Максимальная задержка отправки, мс", milliseconds(max(delays) if delays else None)],
        ["Серий ошибок", len(intervals)],
        ["Суммарное окно ошибок (оценка), с", f"{sum(interval_seconds):.3f}"],
    ])
    versions = Counter(row["version"] or "не указана" for row in ok)
    if versions:
        table("ВЕРСИИ В УСПЕШНЫХ ОТВЕТАХ", ["Версия", "Запросов"], sorted(versions.items()))
    for title, items in (("ОШИБКИ ЗАПРОСОВ", failed), ("ПРОПУСКИ ГЕНЕРАТОРА", skipped)):
        if items:
            counts = Counter(row["error"].split(":", 1)[0] or f"http_{row['http_status']}" for row in items)
            table(title, ["Причина", "Количество"], sorted(counts.items()))
    if intervals:
        def display_time(value):
            return datetime.fromisoformat(value).strftime("%H:%M:%S.%f")[:-3]
        table("СЕРИИ ОШИБОК — ОЦЕНКА ПО ПРОБАМ", [
            "Начало, UTC", "Конец, UTC", "Оценка, с", "Ошибок", "Восстановление",
        ], [
            [display_time(group[0]["started_at"]), display_time(end),
             f"{duration:.3f}", len(group), "да" if recovered else "не наблюдалось"]
            for (group, end, recovered), duration in zip(intervals, interval_seconds)
        ])
        print("Окно: от запуска первой неуспешной пробы до запуска следующей успешной.")
        print("Без восстановления — до завершения последней ошибки. Это НЕ точное время простоя.")
        print("Точность ограничена частотой проб и тайм-аутом запросов.")
    if skipped:
        print("\nВНИМАНИЕ: пропуски генератора — не потери сервиса; для чистого сравнения повтори тест без пропусков.")
    print(f"\nCSV: {path.resolve()}")


def main():
    parser = argparse.ArgumentParser(description="Табличный отчёт по CSV эксперимента.")
    parser.add_argument("csv_file", type=Path, nargs="?", help="По умолчанию — последний эксперимент.")
    args = parser.parse_args()
    path = args.csv_file or max(
        Path(__file__).resolve().parent.glob("expirement-*.csv"), default=None
    )
    if path is None:
        parser.error("CSV экспериментов пока нет. Сначала запусти generate.py.")
    try:
        print_report(path)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
