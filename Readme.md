# NimbusDesk — ДЗ 3 по MLOps

Агент поддержки отвечает по документации NimbusDesk, запрашивает актуальные сведения у отдельного HTTP-сервиса и создаёт обращения после явного подтверждения. PostgreSQL хранит состояние, pgvector используется для поиска документов и памяти. Ответ передаётся по SSE. [Условие задания](ASSIGNMENT.md)

[Быстрая проверка комплекта](SUBMISSION.md) · [Отчёт и результаты](reports/REPORT.md) · [Демо в PowerShell](docs/demo.md) · [Демо в Git Bash](docs/git-bash/demo.md)

## Запуск без ключа

Нужны Docker с Linux-контейнерами и Docker Compose. Вариант с GNU Make выполняется из корня репозитория.

~~~bash
make up CONFIG=test
make seed
make health
make test
~~~

Эквивалент для PowerShell.

~~~powershell
$env:CONFIG_PATH = 'config/test.yaml'
docker compose up -d --build --wait
docker compose exec -T agent python -m nimbus.seed
docker compose exec -T runner python scripts/healthcheck.py
docker compose run --rm --no-deps -e ALLOW_PROCESS_RESTART=0 -e CONFIG_PATH=config/test.yaml -e LLM_API_KEY= agent python -m pytest -q
~~~

`make health` показывает PostgreSQL, предметный сервис и статус LLM. `llm: fake` означает, что активен имитатор для проверки контрактов. `make seed` загружает корпус, обновляет векторы памяти из PostgreSQL и дополняет начальное предметное состояние. Повторный запуск сохраняет обращения. Остановка с сохранением данных — `make down`. `make clean` удаляет том PostgreSQL проекта `nimbusdesk_hw3` с диалогами, памятью, обращениями и индексом.

## Запуск настоящей модели

Локальный профиль запускает Qwen3-4B-Instruct-2507-FP8 в vLLM 0.33.0. Он проверен на NVIDIA RTX 5080 Laptop GPU с 16 ГиБ VRAM и Docker Desktop с WSL2. Первое скачивание включает образ vLLM и около 5 ГБ весов модели. Выделите около 45 ГБ диска под профиль. Снимок модели и образ закреплены в Compose. [Карточка модели](https://huggingface.co/Qwen/Qwen3-4B-Instruct-2507-FP8)

~~~bash
make up LOCAL_LLM=1 CONFIG=baseline
make health LOCAL_LLM=1
make seed LOCAL_LLM=1
make eval LOCAL_LLM=1 CONFIG=baseline RESULTS_DIR=results/tmp/recheck
make eval LOCAL_LLM=1 CONFIG=candidate RESULTS_DIR=results/tmp/recheck
make load LOCAL_LLM=1 CONFIG=candidate CONCURRENCY=1 RESULTS_DIR=results/tmp/recheck
make load LOCAL_LLM=1 CONFIG=candidate CONCURRENCY=4 RESULTS_DIR=results/tmp/recheck
make load LOCAL_LLM=1 CONFIG=candidate CONCURRENCY=8 RESULTS_DIR=results/tmp/recheck
~~~

Нужна модель с потоковыми Chat Completions, вызовами инструментов и контекстом порядка 12 000 токенов. Для OpenAI-совместимого API с внешним провайдером скопируйте `.env.example` в `.env` и укажите `LLM_BASE_URL`, `LLM_MODEL` и `LLM_API_KEY`. Запускайте команды без `LOCAL_LLM=1`. Ключ модели хранится в окружении. Для сверки оценочных расходов используется тариф из конфига. Оценочные команды требуют доступной настоящей модели.

Локальный профиль в PowerShell.

~~~powershell
$stack = @('compose','-f','docker-compose.yml','-f','compose.local.yml','--profile','local-model')
$env:CONFIG_PATH = 'config/baseline.yaml'
docker @stack up -d --build --wait --wait-timeout 1800
docker @stack exec -T agent python -m nimbus.seed
docker @stack exec -T runner python scripts/healthcheck.py
docker @stack exec -T runner python scripts/eval_runner.py --require-llm --config config/baseline.yaml --cases data/cases_eval.jsonl --attempts 2 --out results/tmp/recheck/eval/baseline
docker @stack exec -T runner python scripts/eval_runner.py --require-llm --config config/baseline.yaml --cases data/cases_custom.jsonl --attempts 2 --out results/tmp/recheck/custom/baseline
docker @stack exec -T runner python scripts/eval_runner.py --require-llm --config config/baseline.yaml --cases data/cases_retry.jsonl --attempts 2 --out results/tmp/recheck/retry/baseline
~~~

Для candidate установите `$env:CONFIG_PATH = 'config/candidate.yaml'`, выполните `docker @stack up -d --no-deps --force-recreate --wait agent` и замените `baseline` на `candidate` в трёх командах оценки. Затем запустите нагрузку на этой же конфигурации. Повторные результаты сохраняются в `results/tmp/recheck/`.

~~~powershell
foreach ($n in 1,4,8) {
    docker @stack exec -T runner python scripts/load_runner.py --require-llm --config config/candidate.yaml --concurrency $n --out results/tmp/recheck/load/candidate
}
~~~

## Клиент и наблюдаемость

~~~bash
docker compose exec -T agent python -m nimbus.cli --user alice chat --session demo --message "Можно загрузить файл 800 МиБ на Team?"
~~~

Учебные идентичности `alice`, `anton`, `olga` и `boris` определяются токенами из окружения. `alice` и `anton` — участники Aurora, `olga` — оператор Aurora, `boris` — участник Borealis. Swagger API агента доступен на [localhost:8000/docs](http://127.0.0.1:8000/docs). Для [просмотра трасс](http://127.0.0.1:8000/traces) войдите как `admin` с паролем из `ADMIN_TOKEN`, учебное значение `dev-admin`. Офлайн-трассы лежат в `results/traces/`.

`POST /v1/chat` принимает `session`, `text` и опциональный `idempotency_key`. Событие `request.started` сообщает идентификатор. Текст передаётся в `message.delta`, служебные события инструментов и ошибок идут отдельно. `message.completed` содержит финальный текст и, при подготовке обращения, `proposal_id`. `request.completed` сообщает конечное состояние. Подтверждение обрабатывает `POST /v1/proposals/{proposal_id}/confirm`. Ключ идемпотентности передаётся в теле запроса. Для чтения, записи, изменения и удаления памяти используется `/v1/memory`.

Смена конфигурации — `make switch LOCAL_LLM=1 CONFIG=candidate`, откат — `make switch LOCAL_LLM=1 CONFIG=baseline`. Пошаговая демонстрация с командами для проверяющего дана в [docs/demo.md](docs/demo.md).

Hydra собирает профили `baseline`, `candidate` и `test` из общих настроек и групп для модели и поиска. В `baseline` и `candidate` используется одна группа `llm: auto`. Стратегию поиска задаёт группа `retrieval`. `vector` берёт первые 5 результатов, а `reranked` переранжирует 12 кандидатов и передаёт до 5. Профиль `test` выбирает `llm: fake` и промпт `v1`. [Общие настройки](config/common.yaml) · [Модели](config/llm/) · [Стратегии поиска](config/retrieval/)
