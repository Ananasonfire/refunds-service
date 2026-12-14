# Возвраты денег за оплаченные заказы

Сервис полных и частичных возвратов на Python, FastAPI и PostgreSQL. Два оператора одновременно запрашивают по 700 ₽ при платеже 1 000 ₽. Сервис принимает один возврат. Платёжный симулятор проводит выплату, но ответ теряется. После перезапуска воркер находит прежнюю выплату, а независимый журнал подтверждает, что деньги перечислены один раз.

Данные синтетические. Стенд использует локальный API, воркер и платёжный симулятор с отдельной базой.

## Демо за одну команду

Понадобятся Python 3.13 и работающий Docker с Compose v2.

```bash
python scripts/demo.py --logs .artifacts/demo-compose.log
```

Скрипт собирает контейнеры, поднимает изолированный проект Compose и отправляет два параллельных запроса. Прокси передаёт первый запрос симулятору и разрывает соединение после фиксации выплаты. После проверки журнала скрипт останавливает воркер через `SIGKILL`, создаёт новый контейнер с прямым доступом к симулятору и ждёт итоговый статус. По завершении временные контейнеры и том удаляются.

```text
202 accepted, 409 rejected, available=30000 kopecks, refund_id=...
Provider committed one payout, reply was lost, API still reports PENDING.
SUCCEEDED after restart, one payout=70000 kopecks, available=30000 kopecks.
```

Проверка проходит, если после перезапуска к провайдеру ушёл запрос сверки `GET`, в журнале сохранилась ровно одна выплата, а повторы обеих команд сохранили свои исходные решения. [Скрипт демо](scripts/demo.py) · [Место разрыва ответа](docker/drop_provider_reply.py)

## Архитектура

```mermaid
flowchart LR
    Operator["Оператор"] --> API["FastAPI"]
    API --> Refunds[("PostgreSQL: возвраты")]
    Worker["Воркер"] --> Refunds
    Worker -->|HTTP| Provider["Платёжный симулятор"]
    Provider --> Ledger[("PostgreSQL: операции и выплаты")]
```

- **API** блокирует строку платежа, считает доступную сумму и одной транзакцией сохраняет решение по ключу идемпотентности, резерв и аудит.
- **Воркер** захватывает возврат с токеном аренды, фиксирует возможную отправку и сверяет исход по тому же `refund_id` после сбоя.
- **Симулятор** использует стабильный `refund_id` для повторов и атомарно фиксирует итог и запись выплаты в отдельной базе.

[Модель данных и HTTP-контракты](docs/design.md) · [Матрица сбоев](docs/verification.md) · [План и ADR](PLAN.md)

## Запуск Compose

Выполните из этой папки.

```powershell
docker compose up -d --build --wait
```

PostgreSQL создаёт базу `refunds` при первом запуске. Сервис `setup` добавляет базу `payment_simulator` и роли, применяет миграции и загружает два синтетических платежа по 1 000 ₽. API и воркер подключаются к `refunds`, симулятор — к `payment_simulator`. Swagger UI доступен по адресу [127.0.0.1:8000/docs](http://127.0.0.1:8000/docs). Повторная инициализация сохраняет существующие возвраты и выплаты.

## Выплата и окончательный отказ

```powershell
$refundHeaders = @{
    Authorization = 'Bearer local-demo-token'
    'Idempotency-Key' = [guid]::NewGuid().ToString()
}
$refundOrder = '6611f310-8f25-4334-a158-7fffc1b6c3e1'
$refundBody = '{"amount_kopecks":70000,"reason_code":"DAMAGED_ITEM"}'
$refund = Invoke-RestMethod -Method Post `
    -Uri "http://127.0.0.1:8000/api/v1/orders/$refundOrder/refunds" `
    -Headers $refundHeaders -ContentType 'application/json' -Body $refundBody
$refundStatus = "http://127.0.0.1:8000/api/v1/refunds/$($refund.refund_id)"
Invoke-RestMethod -Uri $refundStatus -Headers $refundHeaders
```

Команда возвращает `202 PENDING`. Повторите `GET` после обработки воркером, чтобы увидеть `SUCCEEDED`. Повтор `POST` с прежним ключом и телом возвращает текущий статус того же возврата. Новый ключ с запросом на 70 000 копеек получает `409 INSUFFICIENT_REFUNDABLE_AMOUNT` с остатком 30 000 копеек.

Для проверки отказа отправьте ту же сумму с новым ключом по заказу `15d9130e-a614-4be3-9eb3-70f92aa6cb35`. По этому платежу симулятор выдаёт окончательный отказ. Возврат переходит в `FAILED` с кодом `PROVIDER_DECLINED`, а зарезервированная сумма снова становится доступна.

Проверить журнал выплат в базе симулятора можно из контейнера PostgreSQL. При первом прогоне ожидается одна выплата на 70 000 копеек по первому возврату.

```powershell
docker compose exec postgres psql -U refunds -d payment_simulator -c "SELECT refund_id, amount_kopecks, currency FROM provider_disbursements;"
```

## Восстановление и диагностика

При неизвестном исходе воркер сохраняет резерв. Следующая попытка начинается со сверки по тому же `refund_id`. Повторы идут с нарастающей задержкой и разбросом в пределах 1–60 секунд. После 15 минут ожидания возврат появляется в `refunds_escalated`, а интервал сверки увеличивается до 5 минут.

1. Проверьте публичный статус и снимите метрики через `GET /metrics` на локальном API. Они показывают число и возраст ожидающих возвратов, длительное ожидание, ошибки, расхождения и повторные захваты истёкших аренд.
2. Найдите события по `refund_id` в `docker compose logs api worker`. Ответ API содержит `X-Request-ID`, который связывает вызов с записью в логе API.
3. Проверьте исход у симулятора или по его журналу. При расхождении сверьте идентификаторы возврата и платежа, сумму и валюту. Резерв действует до подтверждённого исхода.

Интервалы задаются через `REFUNDS_LEASE_SECONDS`, `REFUNDS_RETRY_MIN_SECONDS`, `REFUNDS_RETRY_MAX_SECONDS`, `REFUNDS_ESCALATION_SECONDS` и `REFUNDS_SLOW_RETRY_SECONDS`. Тесты в `tests/test_recovery.py` управляют разрывом ответа и остановкой отдельного процесса на контрольных точках. Они используют временные схемы в двух базах.

## Проверки

В [GitHub Actions](.github/workflows/ci.yml) запускаются Ruff, mypy, тесты с PostgreSQL и та же команда демо. Отчёт pytest и логи контейнеров доступны в артефакте `refund-checks`.

```powershell
python -m venv .venv
$refundPython = '.\.venv\Scripts\python.exe'
& $refundPython -m pip install -e '.[dev]'
& $refundPython -m pytest -m 'not postgres'
$env:REFUNDS_TEST_DATABASE_URL = 'postgresql+psycopg://refunds:refunds-local@127.0.0.1:55432/refunds'
$env:REFUNDS_TEST_PROVIDER_DATABASE_URL = 'postgresql+psycopg://refunds_provider:refunds-provider-local@127.0.0.1:55432/payment_simulator'
& $refundPython -m pytest -m postgres
& $refundPython -m ruff check .
& $refundPython -m mypy
```

Интеграционные тесты создают временные схемы и применяют миграции с нуля в обеих базах. Задайте оба URL, чтобы вместе с тестами приёма команд выполнить сценарии симулятора и воркера. Для подключения нужен пользователь с правом создавать схемы в соответствующей базе. Остальные сценарии описаны в [матрице приёмки](docs/verification.md).
