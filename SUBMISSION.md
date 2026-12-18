# NimbusDesk · проверка ДЗ 3

Распакуйте `NimbusDesk_HW3.zip` и откройте терминал в папке `NimbusDesk_HW3`, где лежит `docker-compose.yml`. Для быстрой проверки нужны Docker с Linux-контейнерами и Docker Compose. Отчёт содержит результаты эксперимента на Qwen и ссылки на исходные попытки. [Отчёт](reports/REPORT.md) · [Требования к сдаче](ASSIGNMENT.md#что-сдавать)

## Быстрая проверка без GPU и ключа

1. Выберите профиль `test`. В PowerShell выполните `$env:CONFIG_PATH = 'config/test.yaml'`. В Git Bash выполните `export CONFIG_PATH=config/test.yaml`.
2. Соберите стенд, загрузите данные и выполните проверки. Команды ниже одинаковы для обеих оболочек.

   ~~~text
   docker compose up -d --build --wait
   docker compose exec -T agent python -m nimbus.seed
   docker compose exec -T runner python scripts/healthcheck.py
   docker compose exec -T runner python tools/validate_data.py
   docker compose run --rm --no-deps -e ALLOW_PROCESS_RESTART=0 -e CONFIG_PATH=config/test.yaml -e LLM_API_KEY= agent python -m pytest -q
   ~~~

   Ожидаются `app: ok`, `postgres: ok`, `domain: ok`, `config: test-1`, `llm: fake` и `15 passed`. [Лог запуска комплекта](results/verification/submission-check.txt)

3. Отправьте вопрос о клиенте Linux.

   ~~~text
   docker compose exec -T agent python -m nimbus.cli --user alice chat --session grading --message "Как пользоваться NimbusDesk на Linux? Есть ли официальный настольный клиент?"
   ~~~

   В ответе ожидаются веб-интерфейс и `linux_client v1`. Возьмите `request_id` из `request.started` и найдите его в просмотрщике трасс. На учебном стенде используются логин `admin` и пароль `dev-admin`. [Просмотрщик трасс](http://127.0.0.1:8000/traces)

## Демонстрация и оценка с LLM

Пошаговое демо включает RAG, актуальный статус, память после перезапуска, подтверждение и повтор записи, границы доступа, обновление индекса и откат. Для каждого шага указано, что искать в ответе или трассе. Из каталога можно запустить любой из 62 кейсов по ID. [Демо в PowerShell](docs/demo.md) · [Демо в Git Bash](docs/git-bash/demo.md)

Для повторения парного эксперимента используйте профиль локальной Qwen и команды для `baseline` и `candidate`. Новые выгрузки направляются в `results/tmp/recheck/`. Для ручной проверки с внешней LLM отдельно описан вариант OpenRouter. [Повтор измерений](README.md#запуск-настоящей-модели) · [Протокол и пороги допуска](docs/experiment.md) · [OpenRouter](docs/git-bash/demo.md#запуск-стенда)

## Доказательства по критериям

| Критерий | Где проверить |
|---|---|
| 1. Развёртывание | [Чистый запуск архива](results/verification/submission-check.txt), [команды](README.md) |
| 2. RAG | [Обновление индекса](results/verification/index_update.json), [пример поиска и цитирования](results/traces/ordinary.json) |
| 3. Инструменты и права | [Контракты](reports/REPORT.md#2-контракты-и-решения), [несколько инструментов](results/traces/multi-tool.json), [заблокированная заметка](results/traces/blocked-note.json) |
| 4. Память | [Демо](docs/demo.md#живые-сценарии), [память после рестарта на Qwen](results/llm/eval/candidate/eval-11/attempt-1.json) |
| 5. Поток, сбои и лимиты | [Сбой до записи](results/verification/confirm-before-write.json), [сбой после записи](results/traces/write-recovery.json), [лимит](results/traces/limited.json), [отмена](results/traces/cancelled.json) |
| 6. Трассы и метрики | [Разбор трасс](reports/REPORT.md#7-трассы-и-ошибки), [сырой нагрузочный замер](results/llm/load/candidate/) |
| 7. Эксперимент | [Dev](results/llm/dev/), [официальный eval](results/llm/eval/), [собственные кейсы](results/llm/custom/), [повторы](results/llm/retry/), [ручная оценка](reports/MANUAL_REVIEW.md) |
| 8. Выпуск и регрессии | [Решение и ограничения](reports/REPORT.md#8-проверки-перед-выпуском-и-откат), [запись отката](results/verification/rollback.json), [тесты](tests/test_core.py) |
