# MCP-сервер Ozon Seller API

MCP-сервер (Model Context Protocol) для Ozon Seller API. Позволяет подключить аккаунт продавца Ozon
к Claude, Cursor, GPT-подобным агентам и любому MCP-клиенту.

## Возможности

**Безопасные (read-only):**
- `seller_info` — кабинет продавца; `seller_rating_summary` — рейтинги продавца
- `products_list`, `product_info`, `product_attributes` — товары и характеристики
- `product_prices`, `product_stocks`, `stocks_by_warehouse_fbo` — цены и остатки (в т.ч. по складам FBO)
- `fbo_postings_list`, `fbs_postings_list`, `posting_info` — отправления
- `finance_totals`, `finance_transactions`, `finance_balance` — транзакции и баланс
- `analytics_data`, `stocks_analytics` — аналитика продаж и остатков
- `local_sale_items_clusters`, `local_sale_clusters_items` — локальность продаж по кластерам (заказы, индекс локальности, потери; [BETA] в Ozon)
- `returns_list`, `reviews_list` — возвраты и отзывы
- `local_sale_items_clusters`, `local_sale_clusters_items` — локальность продаж по кластерам
- `realization_reports_list`, `reports_list` — список закрытых отчётов о реализации и список задач отчётов (номера, статусы, ссылки на CSV)
- `warehouse_list`, `cluster_list` — склады и кластеры
- `supply_orders_list`, `supply_order_details`, `supply_order_bundle` (состав поставки), `supply_draft_info` — заявки на поставку
- `actions_list`, `seller_actions_list` — акции
- `discounts_task_list` — заявки покупателей на скидку (read-only)
- `chats_list`, `chat_history` — чаты с покупателями
- `category_tree`, `category_attributes` — категории и их характеристики
- `find_endpoint` — поиск нужного метода API по ключевому слову

**Изменяют данные (перед вызовом просите подтверждение):**
- `update_stocks` — обновить остатки
- `update_prices` — обновить цены
- `fbs_ship` — собрать отправления FBS
- `supply_draft_create` — создать черновик заявки на поставку
- `realization_report_by_number` — отчёт о реализации по номеру (создаёт задачу отчёта на стороне Ozon)
- `realization_posting_report_by_number` — позаказный отчёт о реализации по номеру отчёта (создаёт задачу отчёта на стороне Ozon)

**Требуют подписку Ozon (без неё Ozon отвечает 403, помечено в описании тула):**
- `realization_by_day_report` — дневной отчёт о реализации (нужна Ozon Premium Plus)
- `reviews_list`, `review_count` — отзывы (нужна Ozon Premium)

**Универсальный:**
- `ozon_api_call` — вызов любого из 498 методов API (из спецификации docs.ozon.ru/api/seller).
  **Крайнее средство**: сначала пробуйте специализированные тула и `find_endpoint`;
  `ozon_api_call` — только когда подходящего инструмента нет.

## Получение ключей

1. В личном кабинете Ozon: **Настройки → API-ключи → Создать ключ**.
2. Роль владельца ключа — администратор. Scopes: **API ключи**, **Продавец**.
3. Клиентский ID (Client-Id) — число на странице ключей.

## Запуск через Docker

### Вариант 1: stdio (локальный клиент, Claude Desktop, Cursor)

```bash
git-файлы уже распакованы в каталог ozon-seller-mcp/

docker build -t ozon-seller-mcp ozon-seller-mcp/

docker run --rm -i \
  -e OZON_CLIENT_ID=123456 \
  -e OZON_API_KEY=ваш_ключ \
  ozon-seller-mcp
```

Конфиг Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "ozon": {
      "command": "docker",
      "args": ["run", "--rm", "-i",
               "-e", "OZON_CLIENT_ID=123456",
               "-e", "OZON_API_KEY=ваш_ключ",
               "ozon-seller-mcp"]
    }
  }
}
```

Для Cursor аналогично — тип подключения `command`.

### Вариант 2: HTTP-сервер (docker compose, удалённые клиенты)

Если контейнер работает за Traefik или другим reverse proxy, укажите порт сервиса
явно через label (в образе нет `EXPOSE` — порт определяется командой запуска; имя сервиса
в label = имя роутера):

```yaml
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.index.rule=Host(`mcp.example.com`)"
      - "traefik.http.services.index.loadbalancer.server.port=8000"
```


```bash
cp .env.example .env       # заполните OZON_CLIENT_ID и OZON_API_KEY
docker compose up -d --build
```

Сервер слушает `http://localhost:8000/mcp` (Streamable HTTP).

Конфиг MCP-клиента:

```json
{
  "mcpServers": {
    "ozon": {
      "type": "http",
      "url": "http://localhost:8000/mcp",
      "headers": { "Authorization": "Bearer ваш_MCP_API_KEY" }
    }
  }
}
```

Логи: `docker compose logs -f`.

## Публикация docker-образа

Локальный образ `antonmarin/ozon-seller-mcp:latest`, собранный `make build`, живёт только на вашей машине.

**Вариант 1 — Docker Hub:**

```bash
docker login
docker tag antonmarin/ozon-seller-mcp:latest antonmarin/ozon-seller-mcp:1.0.0
docker push ваш_логин/ozon-seller-mcp:1.0.0
```

На сервере: `docker compose pull && docker compose up -d`.

**Вариант 2 — GitHub Container Registry (ghcr.io):**

```bash
# нужен PAT с правом write:packages (https://github.com/settings/tokens)
docker login ghcr.io -u <user> -p <PAT>
docker tag antonmarin/ozon-seller-mcp:latest ghcr.io/antonmarin/ozon-seller-mcp:1.0.0
docker push ghcr.io/antonmarin/ozon-seller-mcp:1.0.0
```

### Multi-arch образ (amd64 + arm64)

Образ по умолчанию собирается под архитектуру машины, где выполнялся `docker build`.
Если build был на Apple Silicon, а сервер amd64 — pull упадёт с
`no matching manifest for linux/amd64`. База `python:3.12-slim` multi-arch, поэтому
Dockerfile менять не нужно — достаточно собирать через buildx сразу под обе платформы:

```bash
# локально (один раз настроить builder):
docker buildx create --name multi --driver docker-container --bootstrap
docker buildx use multi

# собрать и запушить обе платформы (или make publish при DOCKER_REPO_* в .env):
docker buildx build --platform linux/amd64,linux/arm64 -t antonmarin/ozon-seller-mcp:latest --push .
```

В CI (GitHub Actions) — два action'а перед build-push:

```yaml
      - uses: docker/setup-qemu-action@v3
      - uses: docker/setup-buildx-action@v3
      - uses: docker/login-action@v3
        with: { registry: docker.io, username: ${{ secrets.DOCKER_USER }}, password: ${{ secrets.DOCKER_PASS }} }
      - uses: docker/build-push-action@v6
        with:
          platforms: linux/amd64,linux/arm64
          push: true
          tags: antonmarin/ozon-seller-mcp:latest,antonmarin/ozon-seller-mcp:1.0.0
```

Заметки:
- локальный `make build` собирает сразу под архитектуру сервера (`PLATFORM?=linux/amd64`) —
  поведение совпадает с продом ещё до публикации;
- QEMU-эмуляция arm64 медленная; для ускорения — матрица джоб (amd64/arm64 на нативных
  раннерах) с последующим слиянием манифестов (`buildx imagetools create`).

**Вариант 3 — без реестра:**

```bash
docker save antonmarin/ozon-seller-mcp:latest -o ozon-mcp-image.tar
# перенести tar на сервер (scp и т.п.), затем:
docker load -i ozon-mcp-image.tar
```

**Публикация наружу:** uvicorn отдаёт plain HTTP — терминацию TLS доверьте
reverse-прокси (caddy: пара строк конфига с автоматическим Let's Encrypt, или nginx + certbot).
После этого адрес вида `https://mcp.<ваш-домен>/mcp` подключается в Алисе как MCP-плагин
с заголовком `Authorization: Bearer <MCP_API_KEY>`.

## Makefile

В каталоге есть Makefile: `make help` покажет список команд с описаниями.
Он автоматически подключает `.env` (создайте его: `cp .env.example .env`).

Основные таргеты:

| Таргет | Что делает |
|---|---|
| `make build` | собрать локальный образ под `PLATFORM` (по умолчанию `linux/amd64` — архитектура сервера) и показать рекомендации `docker scout` |
| `make run` | stdio-режим для Claude Desktop / Cursor |
| `make check` | проверить ключи и связь с Ozon (`--check`) |
| `make verify` | smoke-тест запущенного HTTP-сервера (401 без токена / 200 с токеном) |
| `make token` | сгенерировать `MCP_API_KEY` |
| `make publish` | собрать и запушить multi-arch образ (amd64+arm64) через buildx (`DOCKER_REPO_*` из `.env`) |
| `make inspector` | открыть MCP Inspector для интерактивной проверки |

## Проверка работоспособности

Перед проверками: `cp .env.example .env`, заполните `OZON_CLIENT_ID` и `OZON_API_KEY`;
для HTTP-режима добавьте `MCP_API_KEY` (`make token` сгенерирует).

**1. Ключи и связь с Ozon (реальный вызов API):**

```bash
make check
```

Успех: печатает данные кабинета и строку «Ключи и связь в порядке».

**2. Запуск и smoke-тест MCP-сервера:**

```bash
docker compose up          # терминал 1 (foreground, логи видны сразу)
make verify                # терминал 2 (нужен curl)
```

Проверка ожидает, что сервер слушает порт из `PORT` (по умолчанию 8000).

Ожидаемый вывод: `без токена: 401`, `с токеном: 200`, `OK`. Полные curl-команды можно
посмотреть командой `make -n verify` и запустить вручную.

Проверка одинакова для любого способа запуска — меняется только `MCP_URL`:

```bash
# прямая проверка контейнера (compose публикует порт только на 127.0.0.1):
make verify

# проверка полной цепочки TLS → reverse proxy → контейнер → аутентификация:
make verify MCP_URL=https://mcp.example.com/mcp
```

Важно: адрес без домена (например, `http://127.0.0.1:80/mcp` за Traefik) вернёт 404 —
Traefik выбирает роутер по заголовку Host, а `127.0.0.1` под правило не попадает.
Поэтому для проверки через прокси всегда указывайте домен в MCP_URL.

Healthcheck контейнера в `docker-compose.yml` сам шлёт initialize-запрос на `/mcp`
с Bearer-токеном из окружения — ошибок 401 в логах от него не будет.

**3. MCP Inspector (графический тест всех инструментов):**

```bash
make inspector
```

В интерфейсе: Transport = Streamable HTTP, URL = `http://localhost:8000/mcp`,
Header: `Authorization = Bearer <MCP_API_KEY>` → Connect → Tools.

**4. Быстрый тест из клиента:** попросите агента вызвать `seller_info` — если вернулись
данные кабинета, связка работает целиком (клиент → MCP-сервер → Ozon).

## Переменные окружения

| Переменная | По умолчанию | Описание |
|---|---|---|
| `OZON_CLIENT_ID` | — | идентификатор клиента (обязателен) |
| `OZON_API_KEY` | — | API-ключ (обязателен) |
| `OZON_API_URL` | `https://api-seller.ozon.ru` | базовый URL |
| `OZON_MAX_CHARS` | `80000` | максимальный размер ответа инструмента в символах |
| `OZON_RETRY_MAX` | `3` | число повторов при HTTP 429 |
| `MCP_API_KEY` | — | Bearer-токен доступа к HTTP-эндпоинту (обязателен для streamable-http/sse) |

## Важно

SDK `mcp` при локальном bind (127.0.0.1/localhost) автоматически включает защиту от DNS
rebinding — она отбивает запросы с «чужим» заголовком Host (статус 421). В этом сервере
защита отключена явно: доступ к HTTP-транспорту закрыт Bearer-токеном, а за reverse proxy
(Traefik, caddy) адресацию контролирует он. Если запускаешь сервер без Bearer на общедоступном
порте — включи защиту обратно через `transport_security` в `server.py`.



- Ключи храните в `.env` и не коммитьте — `.env` уже в `.gitignore`.
- Ставить реальные остатки/цены/собирать отправления может только изменяющий инструмент —
  перепроверяйте параметры, прежде чем подтвердить вызов.
- API ограничивает частоту запросов; при HTTP 429 сервер повторяет запрос сам.

## Журнал изменений

### v3.28 (02.01.2027)

- Новый тула вместо устаревшего: `realization_posting_report_by_number` — POST
  `/v1/report/finance/realization/number/posting/create`, позаказный отчёт по номеру отчёта
  (номер из `realization_reports_list`). Помечен [ИЗМЕНЯЕТ ДАННЫЕ] по договорённости с владельцем
  (создаёт задачу отчёта на стороне Ozon, товары и деньги не трогает).
- Удалён тул `realization_posting_report` (старый путь `/v1/report/realization/posting/create`,
  month/year): по новости Ozon for dev от 18.11.2026 с 01.11.2026 устаревшие методы не возвращают
  отчёты, сформированные после этой даты — для декабрьского отчёта и позже нужен только новый путь.
- Обновлена подсказка `realization_reports_list`: теперь указывает оба отчёта по номеру и правило
  формирования (первые 5 рабочих дней следующего месяца, не позднее 8 числа; формирование идёт
  несколько раз в месяц, пустой ответ по номеру — отчёт за период не сформирован).
- Проверено: py_compile OK; импорт (mcp 1.x); 46 тулов; старого тула нет, новый на месте со схемой
  `number: str`; описания непустые.

### v3.27 (02.01.2027)

- Исправление: у тулов `local_sale_items_clusters` и `local_sale_clusters_items` описание в MCP-схеме было пустым.
  Причина: докстринг был записан как выражение `"""...""" + LOCAL_SALE_DOC` — конкатенация с переменной не является
  докстрингом, Python вычислял и отбрасывал её, FastMCP получал пустой `__doc__`. Дефект существовал в v3.25.
  Исправление: склеенные описания вынесены в константы `_DOC_LOCAL_SALE_ITEMS` и `_DOC_LOCAL_SALE_CLUSTERS`
  и передаются декоратору через `@mcp.tool(description=...)`. Проверено: `list_tools` возвращает непустые описания.
- Проверено: py_compile OK; импорт модуля (mcp 1.x); 46 тулов; payload-конструкторы и распознавание 403-подписки протестированы на заглушке сети.

### v3.26 (02.01.2027)

- Новые тула по отчётам о реализации (пути в endpoints.json уже были; проверены на проде 02.01.2027):
  - `realization_reports_list` — POST `/v1/report/finance/realization/list` [BETA]: номера закрытых отчётов с периодами (from/to не более 31 дня).
  - `realization_report_by_number` — POST `/v1/report/finance/realization/number/create`: отчёт по номеру → код задачи; CSV через `reports_list` → `file`. Помечен [ИЗМЕНЯЕТ ДАННЫЕ] по договорённости с владельцем (создаёт задачу отчёта, товары и деньги не трогает).
  - `realization_posting_report` — POST `/v1/report/realization/posting/create`: позаказный отчёт по отправлениям (month/year строками, posting_numbers строкой через запятую или списком). Пуст, пока месячный отчёт за месяц не закрыт. Помечен [ИЗМЕНЯЕТ ДАННЫЕ] по той же причине.
  - `reports_list` — POST `/v1/report/list`: задачи отчётов со статусами и ссылками на CSV (page_size 1–1000).
- Подписочно-зависимые методы добавлены/помечены явно (по запросу владельца):
  - `realization_by_day_report` — POST `/v1/finance/realization/by-day`: **нужна Ozon Premium Plus** (403 «Data is available only with a Premium plus subscription», проверено 02.01.2027).
  - `review_count` — POST `/v2/review/count`: **нужна Ozon Premium** (403 «not available with existing subscription», проверено 31.12.2026).
  - В докстринг `reviews_list` добавлена явная пометка о Premium (сам метод не менялся).
- Все тула и `ozon_api_call`: HTTP 403 распознаёт подписочные блокировки — к сообщению ошибки добавляется «ТРЕБУЕТСЯ ПОДПИСКА Ozon Premium Plus» (message содержит «Premium plus subscription») или «ТРЕБУЕТСЯ ПОДПИСКА Ozon Premium» («not available with existing subscription»).

### v3.25 (01.01.2027)

- **`analytics_data` переработан по свежему swagger** (`POST /v1/analytics/data`):
  - `dimension` теперь отправляется всегда (обязательное поле API); по умолчанию `["sku"]`.
  - Валидация размерностей: `sku`, `spu`, `day`, `week`, `month` (всем) и `year`, `category1`, `category2`, `brand`, `modelID`, `descriptionType` (только Premium Plus).
  - Валидация метрик (до 14 шт): всем — `revenue`, `ordered_units`; Premium Plus — `hits_view*`, `hits_tocart*`, `session_view*`, `conv_tocart*`, `returns`, `cancellations`, `delivered_units`, `position_category`. Из докстринга убраны несуществующие метрики и размерности (`position_query`, `cluster_name` и др.).
  - Сортировка по swagger — `sort: [{"key", "order"}]`; старый ключ `by` принимается и пересылается как `key`, `order` нормализуется в ASC/DESC.
  - `filters` проверяются на ключи `key`/`op`/`value` (по swagger: `op` — EQ/GT/GTE/LT/LTE, значение — строка); добавлен параметр `offset` для пагинации.
  - Даты валидируются локально (YYYY-MM-DD) с понятной подсказкой.
- Проверено: py_compile OK; импорт модуля (mcp 1.30); 40 тулов; 10 поведенческих тестов на заглушке сети (тело запроса, нормализация `sort`, клемпинг `limit`, подсказки на невалидный ввод). Тул подтверждён на проде вызовом от 31.12 — цифры совпали с `ozon_api_call`.

### v3.24 (31.12.2026)
- Три новых read-only тула (пути сверены со swagger от 31.12):
  - `local_sale_items_clusters` — POST `/v1/analytics/local-sale/items-clusters/info` [BETA]: локальность продаж товара по кластерам — фактические заказы (total_quantity/local_quantity), индекс локальности, потери Ozon с причинами (NO_SUPPLIES_TO_CLUSTER / MISSING_ITEMS_IN_CLUSTER / FREQUENT_OUT_OF_STOCK). Замена прогнозным рекомендациям Ozon по кластерам (метод рекомендаций в API не существует). `skus` обязателен; пагинация через `offset`; сортировка sort_by (IMPACT_SHARE/LOCALITY/OVERPAYMENT_TOTAL/OVERPAYMENT_NON_LOCAL/OVERPAYMENT_DELTA) и sort_dir.
  - `local_sale_clusters_items` — POST `/v1/analytics/local-sale/clusters-items/info` [BETA]: обратный срез (кластер → товары); `macrolocal_cluster_to_ids` обязателен, `skus` опционален.
  - `supply_order_bundle` — POST `/v1/supply-order/bundle`: товарный состав поставки/заявки по bundle_id из supply_order_details (details сам состав не возвращает). limit 1–100, пагинация через last_id (SKU последнего элемента страницы).
- Период у local-sale — `filter.period` (`from`/`to`, YYYY-MM-DD, верхняя граница может быть сегодняшним днём). Параметры-списки — только строки (Union[int, str, list[str]]), по правилу v3.23.
- Валидация параметров локальная с подсказками (даты YYYY-MM-DD, enum-ы delivery_schema/sort_by/sort_dir/supply_period/overpayment_reasons/sort_field, лимиты 1–1000 и 1–100).
- На проде проверены прямым ozon_api_call 31.12: оба local-sale метода и bundle работают (bundle: 10 шт СКА-ПЩПК-Б в заявке в Новосибирск).

### v3.23 (29.12.2026)
- Уточнение фикса v3.22: массивы целых (`skus=[123]`, `product_ids=[123]`) отклоняются платформой даже с плоской схемой `items: integer`; массивы строк при этом проходят (проверено на проде 29.12: products_list(product_ids=["7043088222"]) OK). Валидатор платформы не принимает массивы чисел независимо от структуры items — вложенный anyOf ни при чём.
- Итоговое решение: параметры-списки идентификаторов теперь `Union[int, str, list[str]]` — массивы только из строк; сервер приводит к числам через _id_list. В докстрингах указано, что массивы целых платформа не валидирует.

### v3.22 (29.12.2026)
- Попытка починки array-of-int: union `Union[int, str, list[int], list[str]]` вместо `Union[int, str, list[Union[int, str]]]` — схемы стали плоскими (без вложенного anyOf в items), но массивы целых на платформе всё равно отклонялись; остался в истории.

### v3.21 (29.12.2026)
- Новый read-only тул `discounts_task_list` — заявки покупателей на скидку (POST /v2/actions/discounts-task/list): status ALL/NEW/APPROVED/DECLINED, limit только 5/10/15/20/30/50 (невалидное значение возвращает подсказку, а не 400 от Ozon), пагинация через last_id. В докстринге зафиксировано: email/имя/фамилия в заявке — это сотрудник продавца, обработавший заявку (подтверждено swagger), а не покупатель.
- Докстринг `ozon_api_call` и README: универсальный вызов явно помечен как крайнее средство — сначала специализированные тула и find_endpoint.

### v3.20 (29.12.2026)
- Диагностика ошибок стала честнее: при HTTP 404 сервер теперь читает тело ответа Ozon и показывает его, если оно есть («not found» и прочие обычные 404 больше не путаются с блокировкой тарифа). Заготовка «ПРОБЛЕМА В ТАРИФЕ» применяется только к голому 404 без тела и сформулирована как вероятная причина, а не факт.
- Пометка при HTTP 403 переименована в «ВОЗМОЖНАЯ БЛОКИРОВКА» — 403 не всегда означает тариф, чаще роль/подписку.
- Поводом послужил кейс `supply_draft_info` (POST /v2/draft/create/info): 404 без тела был слепо помечен как «тариф», хотя метод — часть обычного FBO-потока поставок.

### v3.19 (28.12.2026)
- Новый отдельный тул `available_warehouses` — GET `/v1/supplier/available_warehouses`: склады Ozon, доступные для поставок FBO, с расписанием мощностей по неделям. Больше не нужен универсальный `ozon_api_call` для этого запроса.

### v3.18 (28.12.2026)
- Параметры-списки идентификаторов (`product_ids`, `skus` в `products_list`, `product_info`, `product_attributes`, `product_prices`, `product_stocks`, `stocks_by_warehouse_fbo`) теперь принимают число, строку с запятыми (`"6403361006,6403361007"`) и список из чисел или строк — сервер сам приводит их к нужному виду. Лечит ошибки anyOf-валидации вида «$.product_ids does not match any anyOf variant» у клиентов, которые передают массивы целых нестандартно.
- `404` по пути из справочника помечается явно: «ПРОБЛЕМА В ТАРИФЕ» — Ozon отдаёт 404, когда метод недоступен на тарифе/правах ключа (частый пример — финансовые транзакции при НПД). Замена — `finance_balance` и отчёт о реализации в кабинете.
- `403` дополнен той же подсказкой про тариф/роли ключа.

### v3.17.2 (28.12.2026)
- `finance_balance`: формат дат YYYY-MM-DD (хелпер `_day_dates`).
- `supply_orders_list`: дефолт `states` = активные заявки, корректный enum в докстринге, `limit` по умолчанию 20.
- `category_tree`: параметр `category_id` — поддерево категории без выкачки полного дерева (~1,3 МБ).

### v3.17.1 (28.12.2026)
- `posting_info`: фолбэк для FBO-номеров дополнен окном дат (30 дней).

### v3.17 (28.12.2026)
- Аудит по свежему swagger: исправлено 19 тулов (пагинация `cursor`, обязательные поля, верхнеуровневые параметры, GET-методы и пр.). Выкат по digest решает кэш мутабельного тега `latest` у Timeweb Docker Hub proxy.
