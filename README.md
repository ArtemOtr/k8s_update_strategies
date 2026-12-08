# Обновление сервиса без прерывания обслуживания

Учебный стенд для сравнения **Recreate** и **Blue-Green**.

**Измерения, таблицы и краткие выводы: [RESULTS.md](RESULTS.md).**
Там указано, завершена ли серия, какие попытки исключены и почему.
Последняя серия измерений выполнена первоначальной, более подробной версией
автоматизации; её исходники сохранены в `results/20261206T201420787036Z/sources/`.
Нынешний `experiments/run.py` — упрощённый вариант для новых запусков,
старые результаты он не переписывает.

## Как всё связано

```text
Python-генератор на компьютере
  → IP ноды Minikube:30080/health
  → Service coursework-app
  → готовый Pod приложения
  → Uvicorn → FastAPI
```

Minikube работает с Docker-драйвером: Docker-контейнер `minikube` — одна нода
локального кластера. Образы приложений загружаются в контейнерную среду ноды,
а не запускаются самой командой `minikube image load`.

- **Deployment** поддерживает копии приложения и управляет их обновлением.
- **Service** даёт постоянный адрес и выбирает Pod по меткам.
- **Readiness probe** проверяет `/health` и определяет готовность Pod.
- **Namespace `coursework`** отделяет наш стенд от системных компонентов.
- **Metrics Server** предоставляет CPU и рабочий набор памяти приложения.

## Файлы

```text
test-app-v1/                 FastAPI v1 и Dockerfile
test-app-v2/                 FastAPI v2 и Dockerfile
k8s/namespace.yaml          Namespace
k8s/deployment.yaml         Одна копия, стратегия Recreate
k8s/service.yaml            Постоянный вход NodePort 30080
k8s/blue-green/             Два Deployment и Service с выбором цвета
load/config.yaml           Адрес и параметры нагрузки
load/generate.py           Генератор; CSV рядом с ним
load/report.py             Табличный отчёт по одному CSV
experiments/config.yaml    Повторы, время обновления, сбор ресурсов
experiments/run.py          Автоматизация всей серии
experiments/cluster.py      Подготовка и восстановление Kubernetes-объектов
experiments/resources.py    Сбор CPU/памяти и полноты метрик
experiments/analyze.py      Итоговые JSON и Markdown
results/                   Сырые данные, события, логи и снимки конфигураций
RESULTS.md                 Итоговый отчёт
```

## Что сравниваем

**Recreate:** меняем image одного Deployment с v1 на v2. Старая копия
останавливается до запуска новой.

**Blue-Green:** blue с v1 обслуживает трафик. Запускаем green с v2, ждём её
готовности, переключаем селектор Service на green. Через 15 секунд удаляем
blue. Эти 15 секунд — фиксированное сохранение старой копии, а не простой.

У обеих версий один адрес `/health`. Ответ:

```json
{"status":"ok","version":"v1"}
```

У второй версии поле `version` равно `v2`.

## Подготовка

Из корня проекта:

```bash
uv sync
minikube start --driver=docker
minikube addons enable metrics-server
docker build -f test-app-v1/Dockerfile -t coursework-app:v1 .
docker build -f test-app-v2/Dockerfile -t coursework-app:v2 .
minikube image load --daemon --overwrite=true coursework-app:v1
minikube image load --daemon --overwrite=true coursework-app:v2
kubectl --context minikube apply -f k8s/namespace.yaml -f k8s/deployment.yaml -f k8s/service.yaml
kubectl --context minikube -n coursework rollout status deployment/coursework-app
curl "http://$(minikube ip):30080/health"
```

`imagePullPolicy: Never` запрещает скачивание образа из реестра.
`containerPort: 8000` не открывает внешний порт; с компьютера используем
NodePort 30080. В Lens выбери namespace `coursework`.

## Один ручной прогон

Проверь URL в `load/config.yaml`, затем:

```bash
uv run python load/generate.py
```

По умолчанию: 10 запросов/с, 90 секунд, общий тайм-аут запроса 1 секунда.
Каждый запрос создаёт новое TCP-соединение. Файл результата:
`load/expirement-<дата-время-UTC>.csv`.

Последний CSV можно повторно открыть:

```bash
uv run python load/report.py
```

Или передать путь нужного CSV последним аргументом.

## Вся серия автоматически

```bash
uv run python experiments/run.py
```

**Внимание:** скрипт временно удаляет/пересоздаёт только Deployment нашего
стенда и меняет селектор его Service. Не запускай параллельно ручные обновления.
Посторонние приложения и ноды он не удаляет.

Скрипт:

1. Сохраняет исходные Deployment и Service и копии YAML-конфигураций.
2. Настраивает общий Metrics Server на интервал 10 секунд.
3. Проверяет готовность v1 и наличие её метрик.
4. Проводит контроль без обновления.
5. Чередует по 5 опытов Recreate и Blue-Green; обновление начинается на 30-й секунде.
6. Сохраняет CSV запросов, ресурсов и событий обновления.
7. При невалидном опыте останавливает серию, сохраняет его данные и причину сбоя;
   для повторной попытки нужна новая серия с нуля.
8. В `finally` восстанавливает исходный spec Deployment и селектор Service.
9. Пишет `RESULTS.md`, а также `REPORT.md` и `summary.json` рядом с данными.

Серия занимает примерно 20–30 минут: 11 прогонов по 90 секунд плюс подготовка
копий и ожидание метрик. При невалидном опыте серия останавливается.
Метрики CPU усреднены по окну Metrics Server; истинные короткие пики могут
быть пропущены даже при опросе раз в секунду.

Для повторного анализа сохранённой серии используй `experiments/analyze.py`
с путём к её `session.json`. Упрощённый `run.py` больше не поддерживает
`--resume` и `--smoke`; короткие проверки и прежние серии остались в `results/`.
Новая серия требует исходный Deployment `coursework-app` с образом v1 и не
удаляет заранее существующие `coursework-blue/green`, чтобы не затронуть
чужую конфигурацию.
