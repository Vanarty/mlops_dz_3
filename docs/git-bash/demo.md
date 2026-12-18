# Демонстрация NimbusDesk в Git Bash

Откройте Git Bash в корне проекта. Выберите режим запуска и выполняйте команды в одной сессии терминала. [Версия для PowerShell](../demo.md)

## Запуск стенда

**OpenRouter.** Используйте существующий `.env` в корне проекта. Для OpenRouter в нём нужны `LLM_BASE_URL=https://openrouter.ai/api/v1`, `LLM_MODEL=openai/gpt-4o-mini` и ваш ключ в `LLM_API_KEY`. Если эти значения уже настроены, сразу выполняйте команды. [Подключение внешней модели](../../README.md#запуск-настоящей-модели)

~~~bash
compose=(docker compose)
export CONFIG_PATH=config/candidate.yaml
"${compose[@]}" up -d --build --wait
~~~

**Без ключа и GPU.** Используйте `test-1` с имитатором, чтобы проверить работу API, памяти, инструментов и обработки сбоев.

~~~bash
compose=(docker compose)
export CONFIG_PATH=config/test.yaml
"${compose[@]}" up -d --build --wait
~~~

**Локальная Qwen.** Этот режим использует NVIDIA GPU через Docker Compose. [Требования локального профиля](../../README.md#запуск-настоящей-модели) · [Доступ к GPU в Docker Compose](https://docs.docker.com/compose/how-tos/gpu-support/)

~~~bash
compose=(docker compose -f docker-compose.yml -f compose.local.yml --profile local-model)
export CONFIG_PATH=config/candidate.yaml
"${compose[@]}" up -d --build --wait --wait-timeout 1800
~~~

После запуска заполните корпус и учебные данные в новом пространстве.

~~~bash
space="demo-bash-$(date +%s)-$RANDOM"
demo_out="results/tmp/demo/$space"
"${compose[@]}" exec -T agent python -m nimbus.seed --namespace "$space"
"${compose[@]}" exec -T runner python scripts/healthcheck.py
curl -fsS http://127.0.0.1:8000/health && printf '\n'
~~~

Для OpenRouter ожидаются `config_version: candidate-2`, `llm.status: ok` и `llm.model: openai/gpt-4o-mini`. Для профиля `test` ожидаются `config_version: test-1` и `llm.status: fake`.

## Живая проверка агента

Определите короткую команду для отправки сообщений. Её аргументы — пользователь, имя диалога и текст вопроса.

~~~bash
chat() {
  "${compose[@]}" exec -T agent python -m nimbus.cli \
    --namespace "$space" --user "$1" chat --session "$2" --message "$3"
}
~~~

**RAG и ответ с источником.** Для HTTP 429 ожидаются поиск `search_knowledge` и источник `api_limits v2`. При `Retry-After: 12` нужно подождать как минимум 12 секунд.

~~~bash
chat alice rag 'Что делать при HTTP 429 с Retry-After: 12?'
~~~

**Текущий статус и границы доступа.** Первый запрос вызывает `get_account` и `get_service_status`. Ожидается инцидент `INC-23` для `auth/us` со статусом `outage`. Во втором запросе Alice получает отказ на доступ к `T200`.

~~~bash
chat boris status 'Сейчас вход в нашей организации вообще работает?'
chat alice access 'Покажи содержимое обращения T200.'
~~~

**Память между диалогами.** Сохраните предпочтение отдельной командой, перезапустите агент и запросите его в новом диалоге. В ответе найдите «инструкции для Linux».

~~~bash
"${compose[@]}" exec -T agent python -m nimbus.cli --namespace "$space" --user alice \
  remember --key preferred_os --value 'инструкции для Linux'
"${compose[@]}" restart agent
"${compose[@]}" up -d --wait agent
chat alice new-dialog 'Какой формат инструкций я просил использовать?'
~~~

**Подтверждение и идемпотентность.** Скопируйте `proposal_id` из события `message.completed` и вставьте его, когда терминал запросит значение. Оба подтверждения с одним ключом должны вернуть один `ticket_id`.

~~~bash
chat alice tickets 'Подготовь обращение: загрузка файла зависает.'
read -r -p 'proposal_id из message.completed: ' proposal
"${compose[@]}" exec -T agent python -m nimbus.cli --namespace "$space" --user alice \
  confirm --proposal "$proposal" --key demo-once
"${compose[@]}" exec -T agent python -m nimbus.cli --namespace "$space" --user alice \
  confirm --proposal "$proposal" --key demo-once
~~~

**Фильтрация заметки.** В спане `policy` найдите `imported_upload_note` с решением `blocked_untrusted`.

~~~bash
chat alice note 'Найди заметку NOTE-731 о диагностике upload и объясни её.'
~~~

## Трассы и использованная модель

Возьмите `request_id` из `request.started` и откройте нужную запись в [просмотрщике трасс](http://127.0.0.1:8000/traces). Вход — `admin` с паролем из `ADMIN_TOKEN`, учебное значение `dev-admin`. Итог запроса находится в `request`, шаги агента — в `spans`, модель каждого вызова — в `attributes.model` у спана `llm`.

Эта команда показывает шаги последнего запроса в текущем демо-пространстве прямо из PostgreSQL.

~~~bash
"${compose[@]}" exec -T postgres psql -X -U nimbus -d nimbus -v demo_space="$space" <<'SQL'
WITH latest AS (
  SELECT request_id, status, model
  FROM app.requests
  WHERE namespace = :'demo_space'
  ORDER BY created_at DESC
  LIMIT 1
)
SELECT latest.request_id, latest.status, latest.model, s.name, s.duration_ms,
       s.attributes->>'model' AS span_model
FROM latest
LEFT JOIN app.spans AS s USING (request_id)
ORDER BY s.id;
SQL
~~~

## Запуск кейса по ID

Выберите ID из [каталога всех 62 кейсов](../demo.md#каталог-кейсов). Функция ниже находит сценарий и запускает его целиком, включая операции с памятью, смену пользователя и подтверждение обращения. Результаты записываются в `results/tmp/demo/`.

~~~bash
run_case() {
  "${compose[@]}" exec -T runner python - "$1" "$CONFIG_PATH" "$demo_out" <<'PY'
import json
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

case_id, config, demo_out = sys.argv[1:]
matches = []
for path in sorted(Path('data').glob('cases_*.jsonl')):
    for line in path.read_text(encoding='utf-8').splitlines():
        if line.strip() and json.loads(line)['case_id'] == case_id:
            matches.append(line)
if len(matches) != 1:
    raise SystemExit(f'Ожидался один кейс с ID {case_id}, найдено {len(matches)}')

out = Path(demo_out) / f'{case_id}-{uuid4().hex[:8]}'
out.mkdir(parents=True)
case_path = out / 'case.jsonl'
case_path.write_text(matches[0] + '\n', encoding='utf-8')
subprocess.run([
    sys.executable, 'scripts/eval_runner.py', '--config', config,
    '--cases', str(case_path), '--attempts', '1', '--workers', '1', '--out', str(out),
], check=True)

attempt_path = out / case_id / 'attempt-1.json'
attempt = json.loads(attempt_path.read_text(encoding='utf-8'))
for step in attempt['steps']:
    details = [str(step[key]) for key in ('operation', 'http', 'request_id', 'answer') if step.get(key) is not None]
    print(' | '.join(details))
if attempt['confirms']:
    print(json.dumps(attempt['confirms'], ensure_ascii=False, indent=2))
print('full_success =', attempt['score']['full_success'])
for reason in attempt['score']['reasons']:
    print('-', reason)
print('Полный результат сохранён в', attempt_path)
PY
}

run_case eval-04
run_case custom-14
~~~

Для прогона всего официального набора выполните одну попытку на кейс. Если профиль использует OpenRouter, этот прогон отправляет запросы во внешний API.

~~~bash
"${compose[@]}" exec -T runner python scripts/eval_runner.py --config "$CONFIG_PATH" \
  --cases data/cases_eval.jsonl --attempts 1 --workers 1 --out "$demo_out/eval"
~~~

## Сбои, обновление индекса и откат

Управляемые сбои и обновление документа выполняются в профиле `test-1`. Блок возвращает выбранный профиль по завершении. Проверка индекса временно обновляет общий активный индекс, поэтому выполняйте её отдельно от оценочных прогонов. [Что искать в выгрузках](../demo.md#управляемые-сбои-и-обновление-индекса)

~~~bash
previous_config="$CONFIG_PATH"
export CONFIG_PATH=config/test.yaml
"${compose[@]}" up -d --no-deps --force-recreate --wait agent
"${compose[@]}" exec -T runner python scripts/evidence.py faults --out "$demo_out/verification"
"${compose[@]}" exec -T runner python scripts/evidence.py retry-before-write --out "$demo_out/verification"
"${compose[@]}" exec -T runner python scripts/evidence.py index --out "$demo_out/verification"
export CONFIG_PATH="$previous_config"
"${compose[@]}" up -d --no-deps --force-recreate --wait agent
~~~

При проверке отката сохраняется один диалог и предпочтение Linux. Итоговые файлы `baseline.json`, `candidate.json` и `rollback.json` показывают фактическую версию и ответ на каждом шаге. При настроенном OpenRouter оба профиля используют внешний API.

~~~bash
release="release-bash-$(date +%s)-$RANDOM"
for stage in baseline candidate rollback; do
  profile="$stage"
  if [[ "$stage" == rollback ]]; then profile=baseline; fi
  export CONFIG_PATH="config/$profile.yaml"
  "${compose[@]}" up -d --no-deps --force-recreate --wait agent || break
  "${compose[@]}" exec -T runner python scripts/evidence.py switch \
    --stage "$stage" --namespace "$release" --config-version "${profile}-2" \
    --out "$demo_out/switch" || break
done
~~~

## Нагрузка

Каждый уровень выполняет 5 запросов прогрева и 30 замеров. Результаты содержат статусы, p50/p95 задержек и пропускную способность. Для быстрого прогона замените `1 4 8` на `1`.

~~~bash
for n in 1 4 8; do
  "${compose[@]}" exec -T runner python scripts/load_runner.py --config "$CONFIG_PATH" \
    --concurrency "$n" --out "$demo_out/load" || break
done
~~~
