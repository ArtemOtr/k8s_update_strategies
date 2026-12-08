import argparse
import csv
import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from statistics import median

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "load"))
from report import error_intervals, percentile, successful


def read_csv(path):
    with Path(path).open(newline="", encoding="utf-8") as file:
        return list(csv.DictReader(file))


def summarize(trial, session_dir):
    folder = session_dir / trial["directory"]
    result = dict(trial)
    if not (folder / "requests.csv").exists():
        return result
    rows = read_csv(folder / "requests.csv")
    sent = sorted((r for r in rows if r["started_at"]), key=lambda r: r["started_at"])
    ok = [r for r in sent if successful(r)]
    bad = [r for r in sent if not successful(r)]
    intervals = error_intervals(sent)
    spans = [
        (datetime.fromisoformat(end) - datetime.fromisoformat(group[0]["started_at"])).total_seconds()
        for group, end, _ in intervals
    ]
    result.update({
        "planned": len(rows), "sent": len(sent), "ok": len(ok),
        "failed": len(bad), "skipped": len(rows) - len(sent),
        "outage_estimate_s": sum(spans),
        "error_series": len(intervals),
        "versions": dict(Counter(r["version"] for r in ok)),
        "errors": dict(Counter(r["error"].split(":", 1)[0] for r in bad)),
        "p95_ms": percentile([float(r["latency_ms"]) for r in ok], .95) if ok else None,
    })
    events = read_csv(folder / "events.csv")
    update = next((e for e in events if e["event"] == "update_requested"), None)
    v2 = [r for r in ok if r["version"] == "v2"]
    if update and v2:
        result["first_v2_after_update_s"] = (
            min(datetime.fromisoformat(r["finished_at"]) for r in v2)
            - datetime.fromisoformat(update["timestamp"])
        ).total_seconds()
    resources = read_csv(folder / "resources.csv")
    complete = [r for r in resources if r["complete"] == "True" and not r["error"]]
    result["resource_samples"] = len(resources)
    result["complete_resource_samples"] = len(complete)
    result["max_running_pods"] = max((int(r["running_pods"]) for r in resources if r["running_pods"]), default=0)
    result["max_measured_pods"] = max((int(r["measured_pods"]) for r in complete), default=0)
    if complete:
        result["memory_max_mib"] = max(float(r["memory_mib"]) for r in complete)
        result["cpu_max_millicores"] = max(float(r["cpu_millicores"]) for r in complete)
        result["cpu_median_millicores"] = median(float(r["cpu_millicores"]) for r in complete)
        result["max_metric_age_s"] = max(float(r["max_metric_age_seconds"]) for r in complete)
    if update:
        update_end = next((e for e in events if e["event"] == "update_complete"), None)
        if update_end:
            begin = float(update["elapsed_seconds"])
            end = float(update_end["elapsed_seconds"])
            phases = {
                "до": [r for r in complete if float(r["elapsed_seconds"]) < begin],
                "обновление": [r for r in complete if begin <= float(r["elapsed_seconds"]) <= end],
                "после": [r for r in complete if float(r["elapsed_seconds"]) > end],
            }
            result["resource_phases"] = {
                phase: {
                    "samples": len(items),
                    "cpu_median_millicores": median(float(r["cpu_millicores"]) for r in items),
                    "memory_median_mib": median(float(r["memory_mib"]) for r in items),
                    "memory_max_mib": max(float(r["memory_mib"]) for r in items),
                }
                for phase, items in phases.items() if items
            }
    return result


def volume(paths):
    lines = objects = size = 0
    for path in paths:
        text = path.read_text()
        lines += sum(bool(line.strip()) and not line.lstrip().startswith("#") for line in text.splitlines())
        objects += sum(document is not None for document in yaml.safe_load_all(text))
        size += len(text.encode("utf-8"))
    return {"objects": objects, "lines": lines, "bytes": size}


def fmt(value, digits=3):
    return "н/д" if value is None else f"{value:.{digits}f}"


def reason_display(trial):
    reason = str(trial.get("reason", "")).strip()
    if "Traceback" in reason:
        details = [
            line.strip().lstrip("| ").strip()
            for line in reason.splitlines()
            if "Error:" in line or "Exception:" in line
        ]
        if details:
            reason = "Ошибка автоматизации/API: " + details[-1]
        elif "ExceptionGroup:" in reason:
            reason = "Сбой обновления: группа исключений (подробности в session.json)"
        else:
            reason = "Ошибка автоматизации/API: см. session.json"
    if trial.get("skipped") and "пропуск" not in reason:
        reason += f"; пропусков генератора: {trial['skipped']}"
    return reason.replace("|", "/").replace("\n", " ") or "—"


def md_table(headers, rows):
    return "\n".join([
        "| " + " | ".join(headers) + " |",
        "| " + " | ".join("---" for _ in headers) + " |",
        *("| " + " | ".join(str(cell) for cell in row) + " |" for row in rows),
    ])


def write_report(session_file):
    session_file = Path(session_file).resolve()
    session = json.loads(session_file.read_text())
    directory = session_file.parent
    restart_check = directory / "post-restart-check.json"
    if restart_check.is_file():
        session["post_restart_check"] = json.loads(restart_check.read_text())
    trials = [summarize(t, directory) for t in session["trials"]]
    valid = [t for t in trials if t.get("valid")]
    strategies = ("recreate", "blue-green")
    grouped = {s: [t for t in valid if t["strategy"] == s] for s in strategies}
    settings = session["load_config"]
    experiment = session["config"]
    base = ROOT / "k8s"
    sizes = {
        "Recreate": volume([base / "namespace.yaml", base / "deployment.yaml", base / "service.yaml"]),
        "Blue-Green": volume([base / "namespace.yaml", base / "blue-green/blue.yaml",
                              base / "blue-green/green.yaml", base / "blue-green/service.yaml"]),
    }
    aggregate = []
    for strategy in strategies:
        items = grouped[strategy]
        def middle(key):
            values = [t[key] for t in items if t.get(key) is not None]
            return median(values) if values else None
        aggregate.append([
            strategy, len(items), fmt(middle("failed"), 0), fmt(middle("outage_estimate_s")),
            fmt(middle("p95_ms"), 2), fmt(middle("memory_max_mib"), 2),
            fmt(middle("cpu_max_millicores"), 2),
        ])
    baseline = [t for t in valid if t["strategy"] == "baseline"]
    state = session.get("status", "running")
    complete = all(len(grouped[s]) == experiment["repeats"] for s in strategies) and bool(baseline)
    if complete:
        lost = {s: sum(t["failed"] for t in grouped[s]) for s in strategies}
        conclusion = (
            f"В {experiment['repeats']} валидных опытах каждой стратегии зарегистрировано "
            f"**{lost['recreate']} неуспешных запросов при Recreate** и "
            f"**{lost['blue-green']} при Blue-Green**."
        )
        if lost["blue-green"] == 0:
            conclusion += " В проверенных прогонах Blue-Green ошибок не дал; это не гарантия абсолютного отсутствия коротких перерывов."
        if lost["blue-green"] < lost["recreate"]:
            conclusion += " В этом стенде переключение двух копий лучше сохранило доступность, чем остановка единственной копии."
    else:
        conclusion = "Серия пока не завершена полностью. Ниже только реально полученные результаты; незавершённые опыты не заменены ожидаемыми числами."
    relative = directory.relative_to(ROOT)
    def artifact_links(trial):
        folder = relative / trial["directory"]
        links = [
            f"[{title}]({folder / filename})"
            for title, filename in (
                ("CSV", "requests.csv"),
                ("ресурсы", "resources.csv"),
                ("события", "events.csv"),
            )
            if (directory / trial["directory"] / filename).is_file()
        ]
        return " / ".join(links) if links else "Файлов нет: опыт не начался"

    env = session.get("environment", {})
    text = [
        "# Сравнение Recreate и Blue-Green: результаты экспериментов",
        "",
        f"Дата начала (UTC): **{session['started_at']}**. Статус серии: **{state}**.",
        f"Режим: **{session.get('mode', 'full')}**. Короткие smoke-проверки не являются основной выборкой.",
        "",
        "## Краткая выжимка",
        "",
        conclusion,
        "",
        "- Recreate: одна копия; старая останавливается до запуска новой.",
        "- Blue-Green: новая копия запускается рядом, Service переключается после её готовности.",
        "- Цена Blue-Green: временно работают две копии, добавляются Deployment и управление переключением.",
        (
            "- Нода и адрес Service одинаковы; после сбоя компьютера между частями "
            "серии Minikube был перезапущен, затем прошёл новый чистый контроль."
            if session.get("resumptions") else
            "- Нода и адрес Service одинаковы; кластер между опытами не перезапускался."
        ),
        "",
        "## 1. Стенд и условия",
        "",
        f"- Kubernetes: `{env.get('kubernetes', 'н/д')}`, Minikube: `{env.get('minikube', 'н/д')}`.",
        f"- Контейнерная среда ноды: `{env.get('runtime', 'н/д')}`; одна нода.",
        f"- Компьютер: `{env.get('host', 'н/д')}`.",
        f"- Память, доступная на компьютере перед серией: {env.get('available_memory_gib', 'н/д')} GiB.",
        f"- Запрос: `GET {settings['url']}`.",
        f"- Частота: **{settings['requests_per_second']} запросов/с**, длительность: **{settings['duration_seconds']} с**.",
        f"- На один полный опыт планируется {settings['requests_per_second'] * settings['duration_seconds']} запросов.",
        f"- Общий тайм-аут запроса: {settings['timeout_seconds']} с; максимум одновременных запросов: {settings['max_in_flight']}.",
        "- Каждый запрос использует новое TCP-соединение: старое keep-alive-соединение не удерживает запросы на blue.",
        "- HTTP 200 и JSON-ответ считаются успешным результатом; версия считывается из JSON.",
        "- CPU request/limit одной копии: 100m/500m; память request/limit: 64Mi/256Mi.",
        "- Образы v1/v2 заранее загружены на ноду. Приложения отличаются версией в ответе/логах, искусственной задержки старта нет.",
        "",
        "## 2. Методика",
        "",
        "1. Контрольный прогон без обновления: v1 должна отвечать без ошибок и пропусков генератора.",
        f"2. Начало обновления назначено на {experiment['update_after_seconds']}-ю секунду от старта нагрузки.",
        "3. Recreate: изменение image единственного Deployment с v1 на v2.",
        "4. Blue-Green: создание green с v2, ожидание readiness, замена селектора Service на green.",
        f"5. Blue сохраняется {experiment['old_version_grace_seconds']} с после переключения, затем удаляется. Это фиксированная политика завершения старых соединений/короткого отката, а не время недоступности.",
        "6. Перед каждым опытом восстанавливается одна готовая копия v1. Обе стратегии чередуются по номеру повтора.",
        "7. Прогон с пропусками генератора, неполным CSV или без подтверждённого перехода на v2 не включается в основное сравнение.",
        "8. Количество повторов, метки времени команд, конфигурации и исходные CSV сохранены рядом с отчётом.",
        "",
        "### Определения",
        "",
        "- **Неуспешный запрос**: отправлен, но получен тайм-аут, ошибка соединения, HTTP не 200 или некорректный JSON. Это клиентское определение «потерянного запроса», не потеря сетевого пакета.",
        "- **Пропуск генератора**: запрос не отправлен из-за отставания расписания или ограничения параллельности; не приписывается приложению.",
        "- **Окно ошибок (оценка)**: серия неуспешных проб по времени их запуска — от первой такой пробы до следующей успешной. Несколько серий суммируются.",
        "- Если восстановление не наблюдалось, граница — завершение последней ошибки; это неполное наблюдение, не доказанное полное время простоя.",
        "- При 10 запросах/с шаг плановых проб — 100 мс, но это **не гарантия точности ±100 мс**: влияют тайм-аут, сеть и задержка отправки.",
        "",
        "## 3. Сводное сравнение",
        "",
        "Медианы по валидным повторам. Память и CPU — сумма по копиям приложения, не по всему кластеру.",
        "",
        md_table(
            ["Стратегия", "Повторов", "Ошибок, медиана", "Окно ошибок, с", "p95 успешных, мс", "Max память*, MiB", "Max CPU*, mCPU"],
            aggregate,
        ),
        "",
        "\\* Max — максимум **наблюдённых** значений. CPU Metrics Server усреднён по его окну, это не мгновенный пик.",
        "1 mCPU = 0,001 процессорного ядра. В таблице — медианы максимумов отдельных опытов.",
        "",
        "### Ресурсы до, во время и после обновления",
        "",
        "Медианы показателей фаз по повторам. Фаза определяется временем опроса; исходное окно CPU может пересекать границу фаз.",
        "",
        md_table(
            ["Стратегия", "Фаза", "CPU, медиана mCPU", "Память, медиана MiB", "Max память*, MiB"],
            [
                [strategy, phase,
                 fmt(median([p["cpu_median_millicores"] for p in values]), 2),
                 fmt(median([p["memory_median_mib"] for p in values]), 2),
                 fmt(median([p["memory_max_mib"] for p in values]), 2)]
                for strategy in strategies for phase in ("до", "обновление", "после")
                if (values := [
                    t["resource_phases"][phase] for t in grouped[strategy]
                    if phase in t.get("resource_phases", {})
                ])
            ],
        ),
        "",
        "## 4. Все попытки и исходные данные",
        "",
        md_table(
            ["Опыт", "Валиден", "Отправлено", "Ошибок", "Пропусков", "Окно ошибок, с", "Max память*, MiB", "Max CPU*, mCPU", "Данные"],
            [
                [t["name"], "да" if t.get("valid") else "нет", t.get("sent", "н/д"),
                 t.get("failed", "н/д"), t.get("skipped", "н/д"),
                 fmt(t.get("outage_estimate_s")), fmt(t.get("memory_max_mib"), 2),
                 fmt(t.get("cpu_max_millicores"), 2),
                  artifact_links(t)]
                for t in trials
            ],
        ),
        "",
        "### Проверка перехода версий и полноты метрик",
        "",
        md_table(
            ["Опыт", "Успешные v1 / v2", "Первый ответ v2 после начала обновления, с", "Max работающих / измеренных копий", "Полные отсчёты ресурсов", "Причина исключения / замечание"],
            [
                [t["name"], f"{t.get('versions', {}).get('v1', 0)} / {t.get('versions', {}).get('v2', 0)}",
                 fmt(t.get("first_v2_after_update_s")),
                 f"{t.get('max_running_pods', 'н/д')} / {t.get('max_measured_pods', 'н/д')}",
                 f"{t.get('complete_resource_samples', 0)} / {t.get('resource_samples', 0)}",
                 reason_display(t)]
                for t in trials
            ],
        ),
        "",
        "## 5. Объём описания стенда",
        "",
        "Одинаково учитываются namespace, Service и Deployment. Строки — непустые, без отдельных строк-комментариев; байты — весь UTF-8-файл. Скрипты измерений и общая установка Minikube сюда не включены.",
        "",
        md_table(["Стратегия", "Объектов", "Строк YAML", "Байт YAML"], [
            [name, values["objects"], values["lines"], values["bytes"]]
            for name, values in sizes.items()
        ]),
        "",
        "- Recreate: `k8s/namespace.yaml`, `k8s/deployment.yaml`, `k8s/service.yaml`.",
        "- Blue-Green: `k8s/namespace.yaml` и три файла в `k8s/blue-green/`.",
        "- У самой процедуры Blue-Green больше действий: запуск green, ожидание готовности, переключение, выдержка, удаление blue. Объём YAML не измеряет всю сложность автоматизации.",
        "",
        "## 6. Ограничения и честная интерпретация",
        "",
        "- Это один локальный компьютер, а не отказоустойчивый промышленный кластер. Исследуется обновление приложения, не отказ ноды.",
        "- Генератор и Minikube делят ресурсы компьютера. Фоновые программы и заполненный swap могут влиять на результаты; другие процессы не отключались.",
        "- Metrics Server настроен на обновление раз в 10 секунд и опрашивается раз в секунду. В `pods_json` сохранены исходные timestamp/window; частые запросы не превращают его в высокочастотный профилировщик.",
        "- Суммы CPU/памяти используются только для отсчётов, где метрики есть для всех работающих Pod приложения. Во время запуска новой копии возможны пропуски метрик.",
        "- Измеряется working set памяти из Metrics Server; это не размер Docker-образа и не requests/limits.",
        "- Новые TCP-соединения — зафиксированный режим теста. Для долгоживущих соединений, WebSocket, базы данных и несовместимых API выводы могут отличаться.",
        "- Отсутствие ошибок означает отсутствие ошибок в наших пробах, а не математическую гарантию нулевого простоя.",
        "- Readiness `/health` доказывает готовность именно этого тестового обработчика, не сложной бизнес-операции.",
        "",
        "## 7. Как повторить",
        "",
        "```bash",
        "uv sync",
        "minikube start --driver=docker",
        "minikube addons enable metrics-server",
        "kubectl --context minikube -n kube-system patch deployment metrics-server --type=strategic --patch-file experiments/metrics-server-patch.yaml",
        "docker build -f test-app-v1/Dockerfile -t coursework-app:v1 .",
        "docker build -f test-app-v2/Dockerfile -t coursework-app:v2 .",
        "minikube image load --daemon --overwrite=true coursework-app:v1",
        "minikube image load --daemon --overwrite=true coursework-app:v2",
        "kubectl --context minikube apply -f k8s/namespace.yaml -f k8s/deployment.yaml -f k8s/service.yaml",
        "uv run python experiments/run.py",
        "```",
        "",
        "Частота/длительность — `load/config.yaml`; число повторов и моменты переключения — `experiments/config.yaml`.",
        f"Повторный анализ этой серии: `uv run python experiments/analyze.py {relative / 'session.json'}`.",
        "",
        "## 8. Состояние после серии",
        "",
        session.get("restoration", "Серия выполняется; восстановление исходного Deployment и Service запланировано в finally."),
        "",
        *(
            [
                f"Проверка после перезапуска компьютера ({check['checked_at']}): "
                f"{check['result']}. Во время перезапуска Minikube был выключен; "
                "состояние стенда проверено до продолжения измерений.",
                "",
            ]
            if (check := session.get("post_restart_check")) else []
        ),
        f"Все артефакты: [`{relative}`]({relative}).",
    ]
    if session.get("error"):
        text += ["", "## Ошибка выполнения", "", "```text", session["error"], "```"]
    if session.get("resumptions"):
        text += [
            "", "## Продолжение после сбоя окружения", "",
            "В середине серии наблюдались задержки планировщика генератора и тайм-ауты "
            "Kubernetes API. Попытка с пропусками не включена в основное сравнение, "
            "но её CSV и ресурсы сохранены в таблице всех попыток.",
            "",
            "После ручного восстановления исходной v1 серия продолжена с новым контрольным "
            "прогоном. Уже валидные опыты не повторялись и не переписывались. "
            "Приложения, образы, манифесты и генератор не менялись — это проверено по SHA-256. "
            "В автоматизации ограничено время получения логов; чтение логов перенесено "
            "за пределы измеряемого окна. Исходники до и после продолжения сохранены.",
            "",
            "Такая серия имеет дополнительный фактор — изменение фоновой нагрузки компьютера. "
            "Для более строгого исследования её стоит повторить на выделенном/разгруженном "
            "компьютере. Результаты не следует обобщать на производственные кластеры.",
            "",
            *(
                f"- Продолжение {item['at']}: [{item['directory']}]({item['directory']})."
                for item in session["resumptions"]
            ),
        ]
    report = "\n".join(text) + "\n"
    (ROOT / "RESULTS.md").write_text(report)
    if session.get("diagnostics"):
        report += (
            "\n## 9. Предварительные проверки автоматизации\n\n"
            "Короткие проверки не входят в основную выборку. В первоначальной 15-секундной "
            "проверке новое приложение при Recreate не успело ответить до окончания нагрузки; "
            "такое наблюдение не выдано за полный эксперимент. Основная серия использует "
            "90 секунд и проверяет наличие ответов v1 и v2. Также исправлена настройка "
            "Metrics Server: интервал 10 с должен превышать kubelet-request-timeout, "
            "поэтому последний зафиксирован равным 5 с. Исходные диагностические данные:\n\n"
            + "\n".join(f"- [{path}]({path})" for path in session["diagnostics"]) + "\n"
        )
        (ROOT / "RESULTS.md").write_text(report)
    copy = report.replace(f"]({relative}/", "](").replace(f"]({relative})", "](.)")
    for path in session.get("diagnostics", []):
        copy = copy.replace(f"]({path})", f"](../{Path(path).relative_to('results')})")
    (directory / "REPORT.md").write_text(copy)
    (directory / "summary.json").write_text(json.dumps({
        "trials": trials, "manifest_volume": sizes, "complete": complete,
    }, ensure_ascii=False, indent=2))
    return trials


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("session_json", type=Path)
    write_report(parser.parse_args().session_json)
