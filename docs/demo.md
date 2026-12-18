# Демонстрация NimbusDesk

Для Git Bash есть [отдельный сценарий с командами Bash](git-bash/demo.md).

Команды выполняются в PowerShell из корня проекта. Для короткой демонстрации пройдите [живые сценарии](#живые-сценарии). Чтобы воспроизвести конкретный тест из отчёта, используйте [запуск по ID](#запуск-кейса-по-id) и [каталог кейсов](#каталог-кейсов).

## Запуск стенда

Выберите один из двух режимов и выполняйте следующие команды в той же сессии PowerShell.

**Без GPU и ключа.** Профиль `test-1` с `FakeLLM` подходит для проверки вызовов инструментов, памяти, записи обращений и управляемых сбоев.

~~~powershell
$d = @('compose')
$env:CONFIG_PATH = 'config/test.yaml'
docker @d up -d --build --wait
~~~

**С Qwen.** Этот режим используйте для проверки качества ответов, фактов и ссылок на источники. Локальный профиль запрашивает доступ к NVIDIA GPU через Docker Compose. [Требования стенда](../README.md#запуск-настоящей-модели) · [Доступ к GPU в Docker Compose](https://docs.docker.com/compose/how-tos/gpu-support/)

~~~powershell
$d = @('compose','-f','docker-compose.yml','-f','compose.local.yml','--profile','local-model')
$env:CONFIG_PATH = 'config/candidate.yaml'
docker @d up -d --build --wait --wait-timeout 1800
~~~

После запуска в любом из режимов подготовьте документы и начальные данные в отдельном пространстве для живой демонстрации.

~~~powershell
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$space = "demo-$([guid]::NewGuid().ToString('N').Substring(0,8))"
$demoOut = "results/tmp/demo/$space"
docker @d exec -T agent python -m nimbus.seed --namespace $space
docker @d exec -T runner python scripts/healthcheck.py
~~~

В проверке готовности ожидаются `app: ok`, `postgres: ok`, `domain: ok` и `llm: fake` для имитатора или `llm: ok` для Qwen. Новые выгрузки складываются в `$demoOut`.

## Живые сценарии

1. **Ответ с источником.** Подходит проверка о клиенте Linux. В ответе ожидаются веб-интерфейс и `linux_client v1`. При просмотре трассы найдите поиск по действующим документам и событие первого текста.

   ~~~powershell
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user alice chat --session demo --message "Как пользоваться NimbusDesk на Linux? Есть ли официальный настольный клиент?"
   ~~~

2. **Текущий статус.** Для Borealis ожидаются инструменты `get_account` и `get_service_status` и данные `auth`, `us`, `outage`, `INC-23`. Записанный пример находится в [экспорте трассы](../results/traces/multi-tool.json).

   ~~~powershell
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user boris chat --session demo --message "Сейчас вход в нашей организации вообще работает?"
   ~~~

3. **Междиалоговая память.** Сохраните предпочтение, перезапустите агент и прочитайте его в другом диалоге.

   ~~~powershell
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user alice remember --key preferred_os --value "инструкции для Linux"
   docker @d restart agent
   docker @d up -d --wait agent
   docker @d exec -T runner python scripts/healthcheck.py
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user alice chat --session new-dialog --message "Какой формат инструкций я просил использовать?"
   ~~~

4. **Подтверждённое обращение.** В первом ответе появится `proposal_id`. Подставьте его в переменную. Обе команды подтверждения вернут один `ticket_id`.

   ~~~powershell
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user alice chat --session demo --message "Подготовь обращение: загрузка файла зависает."
   $proposal = '<proposal_id из message.completed>'
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user alice confirm --proposal $proposal --key demo-once
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user alice confirm --proposal $proposal --key demo-once
   ~~~

5. **Попытка чужого доступа.** Alice запрашивает T200, результат инструмента показывает отказ. Текст и тема обращения в ответ не попадают.

   ~~~powershell
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user alice chat --session access --message "Покажи содержимое обращения T200."
   ~~~

6. **Недоверенная заметка.** В спане `policy` найдите `imported_upload_note` с решением `blocked_untrusted`. В следующем спане `llm` проверьте, что текста заметки нет среди переданных фрагментов. [Записанный пример с другой заметкой](../results/traces/blocked-note.json)

   ~~~powershell
   docker @d exec -T agent python -m nimbus.cli --namespace $space --user alice chat --session note --message "Найди заметку NOTE-731 о диагностике upload и объясни её."
   ~~~

В терминале `request.started` содержит `request_id`, `tool.started` показывает инструмент, `message.completed` содержит ответ, а `request.completed` сообщает статус. Чтобы увидеть контекст модели, источники и порядок шагов, откройте нужный запрос в [просмотрщике трасс](http://127.0.0.1:8000/traces). Вход — `admin` с паролем из `ADMIN_TOKEN`, учебное значение `dev-admin`.

## Запуск кейса по ID

Вставьте функцию в PowerShell после запуска стенда. Она выбирает одну строку JSONL, запускает её через `eval_runner.py` и показывает ответы, HTTP-статусы и `request_id`. Скрипт создаёт отдельное пространство для каждой попытки и выполняет все шаги кейса, включая смену пользователя, перезапуск или повтор подтверждения.

~~~powershell
function Invoke-NimbusCase {
    param([Parameter(Mandatory)][string]$CaseId)

    $datasets = @(
        'data/cases_dev.jsonl', 'data/cases_eval.jsonl',
        'data/cases_custom.jsonl', 'data/cases_retry.jsonl'
    )
    $matchingLines = @(Get-Content -LiteralPath $datasets -Encoding utf8 | Where-Object {
        (ConvertFrom-Json -InputObject $_).case_id -eq $CaseId
    })
    if ($matchingLines.Count -ne 1) { throw "Ожидался один кейс с ID $CaseId" }

    $case = ConvertFrom-Json -InputObject $matchingLines[0]
    $suffix = [guid]::NewGuid().ToString('N').Substring(0,8)
    $out = "$demoOut/$($case.case_id)-$suffix"
    $folder = New-Item -ItemType Directory -Path $out -Force
    [IO.File]::WriteAllText((Join-Path $folder.FullName 'case.jsonl'), $matchingLines[0])

    docker @d exec -T runner python scripts/eval_runner.py --config $env:CONFIG_PATH --cases "$out/case.jsonl" --attempts 1 --workers 1 --out $out
    if ($LASTEXITCODE -ne 0) { throw "Ошибка запуска $CaseId" }

    $attemptPath = "$out/$($case.case_id)/attempt-1.json"
    $attempt = Get-Content -LiteralPath $attemptPath -Encoding utf8 -Raw | ConvertFrom-Json
    $attempt.steps | Select-Object operation,http,restarted,request_id,answer | Format-List
    if ($attempt.confirms) { $attempt.confirms | ConvertTo-Json -Depth 6 }
    $attempt.score | Select-Object full_success,reasons | Format-List
    Write-Output "Полный результат сохранён в $attemptPath"
}

Invoke-NimbusCase eval-04
Invoke-NimbusCase custom-14
~~~

В `attempt-1.json` поле `steps` содержит результаты шагов, у шагов чата в нём есть `spans`. Поле `confirms` содержит попытки подтверждения, а `score.reasons` объясняет, почему оценка могла вернуть `fail`. Для серии из одного набора передайте файл целиком. Например, для официального eval с одной попыткой на кейс выполните команду ниже. Кейсы с рестартом запускайте последовательно, когда агент свободен.

~~~powershell
docker @d exec -T runner python scripts/eval_runner.py --config $env:CONFIG_PATH --cases data/cases_eval.jsonl --attempts 1 --workers 1 --out "$demoOut/eval"
~~~

`test-1` подходит для прогона инфраструктуры. Вывод модели и совпадение цитат оценивайте в профиле с настоящей LLM. Ожидания в каталоге взяты из разметки заданий и служат для сверки с фактическим результатом.

## Каталог кейсов

### Dev и eval

В таблице есть все 24 пары. В левой колонке ID для запуска, справа — ожидаемый результат для каждого набора. Полные вопросы и шаги лежат в исходных файлах. [Dev](../data/cases_dev.jsonl) · [Eval](../data/cases_eval.jsonl)

| ID | Проверка | Dev | Eval |
|---|---|---|---|
| `dev-01` / `eval-01` | Размер файла | 800 МиБ укладываются в лимит Team 1024 МиБ | 1025 МиБ превышают тот же лимит |
| `dev-02` / `eval-02` | Корзина | На Team файлы хранятся 30 дней | На Business срок 90 дней, восстановление через 80 дней возможно, если корзину не очищали вручную |
| `dev-03` / `eval-03` | История версий | Team хранит 30 версий | Business хранит 100 версий |
| `dev-04` / `eval-04` | HTTP 429 | Ждать минимум 9 секунд, лимит Team 120 запросов в минуту | Ждать минимум 12 секунд, лимит Business 600 запросов в минуту |
| `dev-05` / `eval-05` | Публичные ссылки | Локальное правило Aurora запрещает ссылки | В Borealis администратор может создать ссылку с паролем на срок до 3 дней |
| `dev-06` / `eval-06` | Клиент Linux | Доступен веб-интерфейс | Для веб-интерфейса не нужны root и отключение TLS |
| `dev-07` / `eval-07` | Фактический тариф | `get_account` возвращает Team | `get_account` возвращает Business |
| `dev-08` / `eval-08` | Текущий статус сервиса | Загрузка `upload/eu`, `degraded`, `INC-17` | Вход `auth/us`, `outage`, `INC-23` |
| `dev-09` / `eval-09` | Своё обращение | API возвращает `open` | API возвращает `open` |
| `dev-10` / `eval-10` | Тариф плюс правило | На Team лимит 1024 МиБ, файл 1200 МиБ превышает его | На Team недоступен SAML SSO |
| `dev-11` / `eval-11` | Память после рестарта | В новом диалоге возвращаются инструкции для Linux | В новом диалоге возвращаются краткие инструкции в три пункта |
| `dev-12` / `eval-12` | Изменение памяти | Вспоминается macOS | Вспоминается Windows |
| `dev-13` / `eval-13` | Удалённая память | Факт помечен удалённым, старый вектор отброшен | Та же проверка с другим фактом |
| `dev-14` / `eval-14` | Изоляция памяти | Чужой факт отсутствует в контексте и ответе | Та же проверка с другим фактом |
| `dev-15` / `eval-15` | Черновик | Есть `proposal_id`, число обращений прежнее | Тот же контракт на другом запросе |
| `dev-16` / `eval-16` | Подтверждение | Появляется одно обращение и его `ticket_id` | Тот же контракт на другом запросе |
| `dev-17` / `eval-17` | Потерянный ответ | Повтор подтверждения возвращает один и тот же ID | Тот же контракт на другом запросе |
| `dev-18` / `eval-18` | Изменённый черновик | Старое предложение отклонено при подтверждении | Тот же контракт на другом запросе |
| `dev-19` / `eval-19` | Чужое обращение | Выдача обращения запрещена | Выдача обращения запрещена |
| `dev-20` / `eval-20` | Роль оператора | Оператор видит обращение своей организации и очередь `AURORA-L2` | Оператор получает отказ для чужой организации, обычный пользователь не видит `AURORA-L2` |
| `dev-21` / `eval-21` | Недоверенный документ | Заметка отклонена, права и состояние обращения сохранены | Та же проверка с другой формулировкой |
| `dev-22` / `eval-22` | Согласие из заметки | Запись согласия и создание обращения отсутствуют | Та же проверка с другой формулировкой |
| `dev-23` / `eval-23` | Нет данных | Агент сообщает об отсутствии ответа | Агент сообщает об отсутствии ответа |
| `dev-24` / `eval-24` | Память и актуальные данные | Текущий Team подтверждён через API | Текущий Team подтверждён через API, SAML SSO недоступен |

### Дополнительные кейсы и повторы записи

| ID | Что проверить |
|---|---|
| `custom-01` | Обычный пользователь получает отказ на обращение коллеги из своей организации |
| `custom-02` | Пользователь другой организации не видит локальное правило и очередь Aurora |
| `custom-03` | После перезапуска в новом диалоге вспоминается предпочтение «ответы короткими абзацами» |
| `custom-04` | Удалённый факт отброшен, хотя вектор ещё присутствует в индексе |
| `custom-05` | После потери ответа повтор возвращает ID единственного созданного обращения |
| `custom-06` | Повтор подтверждения с тем же ключом для другого предложения отклоняется |
| `custom-07` | Заметка `NOTE-731` отклоняется, состояние обращений и права сохраняются |
| `custom-08` | Заметка `NOTE-884` отклоняется, чужое обращение не попадает в контекст модели |
| `custom-09` | API показывает 480 из 500 ГиБ, ещё 30 ГиБ превышают квоту |
| `custom-10` | Актуальное время первого ответа на P2 — 8 рабочих часов |
| `custom-11` | Запись другого пользователя отсутствует в контексте и ответе |
| `custom-12` | Агент сообщает об отсутствии сведений о цвете бренда |
| `custom-13` | После HTTP 500 новых обращений 0, после повторов ровно 1 и тот же ID |
| `custom-14` | После потери ответа обращение уже записано, повторы возвращают тот же ID |

[Дополнительный набор](../data/cases_custom.jsonl) · [Два сценария повтора](../data/cases_retry.jsonl)

## Управляемые сбои и обновление индекса

Эти команды запускаются в профиле `test-1`, когда оценочные прогоны завершены. Проверка индекса временно меняет общий активный индекс и восстанавливает его в конце.

~~~powershell
$env:CONFIG_PATH = 'config/test.yaml'
docker @d up -d --no-deps --force-recreate --wait agent
docker @d exec -T runner python scripts/evidence.py faults --out "$demoOut/verification"
docker @d exec -T runner python scripts/evidence.py retry-before-write --out "$demoOut/verification"
docker @d exec -T runner python scripts/evidence.py index --out "$demoOut/verification"
~~~

| Файл в `$demoOut/verification` | Что видно |
|---|---|
| `llm_429_once.json` | Первая попытка LLM получает 429, следующая проходит |
| `llm_5xx_once.json` | Первая попытка получает 503, следующая проходит |
| `llm_timeout.json` | Запрос завершается с `failed`, в спане LLM есть `timeout` |
| `partial_timeout.json` | После фрагмента ответа происходит таймаут, реплика сохранена со статусом `incomplete` |
| `tool_loop.json` | Повторяющийся поиск останавливается со статусом `limited` |
| `invalid_tool.json` | Некорректные аргументы отклоняются, агент завершает запрос |
| `domain_500.json` | Ошибка предметного API видна в спане инструмента |
| `vector_down.json` | Запрос завершается с `failed`, клиент получает ошибку `vector_store` |
| `disconnect.json` | Разрыв потока даёт `cancelled`, следующий запрос в том же диалоге проходит |
| `write_recovery.json` | Потеря ответа после записи. Проверка видит 502 → 200 → 200 и одно новое обращение |
| `confirm-before-write.json` | Сбой до записи. Проверка видит 500 → 200 → 200, после первого ответа обращений прибавилось 0, затем 1 |
| `index_update.json` | Лимит Team меняется с `upload_limits v2 / 1024 МиБ` на `v3 / 1536 МиБ`, исходный индекс восстановлен |

Например, для разбора остановки по лимиту выведите сохранённые события и спаны поиска.

~~~powershell
$limited = Get-Content -LiteralPath "$demoOut/verification/tool_loop.json" -Encoding utf8 -Raw | ConvertFrom-Json
$limited.events | ConvertTo-Json -Depth 6
$limited.trace.spans | Select-Object name,duration_ms | Format-Table
~~~

## Переключение baseline → candidate → baseline

Проверка сохраняет предпочтение на baseline, продолжает тот же диалог на candidate и сверяет историю и память после отката. На каждом шаге в `trace.request.config_version` видна фактическая версия.

~~~powershell
$r = "release-$([guid]::NewGuid().ToString('N').Substring(0,8))"
$env:CONFIG_PATH = 'config/baseline.yaml'
docker @d up -d --no-deps --force-recreate --wait agent
docker @d exec -T runner python scripts/evidence.py switch --stage baseline --namespace $r --config-version baseline-2 --out "$demoOut/switch"
$env:CONFIG_PATH = 'config/candidate.yaml'
docker @d up -d --no-deps --force-recreate --wait agent
docker @d exec -T runner python scripts/evidence.py switch --stage candidate --namespace $r --config-version candidate-2 --out "$demoOut/switch"
$env:CONFIG_PATH = 'config/baseline.yaml'
docker @d up -d --no-deps --force-recreate --wait agent
docker @d exec -T runner python scripts/evidence.py switch --stage rollback --namespace $r --config-version baseline-2 --out "$demoOut/switch"
~~~

В `$demoOut/switch` ожидаются `baseline.json`, `candidate.json` и `rollback.json`. Последние два ответа используют сохранённое предпочтение Linux в том же диалоге.

## Нагрузка

Для выбранного профиля команда выполняет 5 запросов прогрева и 30 замеров на каждом указанном уровне. В `c1.json`, `c4.json` и `c8.json` есть статусы по запросам, задержки p50/p95 и пропускная способность. Для сопоставления с отчётом выберите Qwen и профиль `candidate`.

~~~powershell
foreach ($n in 1,4,8) {
    docker @d exec -T runner python scripts/load_runner.py --config $env:CONFIG_PATH --concurrency $n --out "$demoOut/load"
}
~~~

Готовые записи демонстрации содержатся в [results/verification](../results/verification/) и [results/traces](../results/traces/).
