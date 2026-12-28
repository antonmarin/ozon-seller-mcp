"""MCP-сервер для Ozon Seller API.

Запуск:  python server.py                      # stdio (для Claude Desktop, Cursor и т.п.)
         python server.py --transport streamable-http --host 0.0.0.0 --port 8000
         python server.py --check              # проверить ключи и связь с Ozon Seller API

Переменные окружения:
  OZON_CLIENT_ID  — идентификатор клиента (число)
  OZON_API_KEY    — API-ключ
  OZON_API_URL    — базовый URL (по умолчанию https://api-seller.ozon.ru)
  OZON_MAX_CHARS  — лимит символов в ответе инструмента (по умолчанию 80000)
  MCP_API_KEY     — Bearer-токен для доступа к HTTP-эндпоинту (обязателен
                    для streamable-http и sse; для stdio не нужен)
"""
from __future__ import annotations

import asyncio
import difflib
import hmac
import json
import os
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from mcp.server.fastmcp import FastMCP
try:
    # >= 1.21: защита от DNS rebinding; у нас свой слой Bearer-аутентификации,
    # поэтому отключаем её явно (см. README)
    from mcp.server.transport_security import TransportSecuritySettings
except ImportError:  # pragma: no cover
    TransportSecuritySettings = None
from starlette.responses import JSONResponse

BASE_URL = os.getenv("OZON_API_URL", "https://api-seller.ozon.ru").rstrip("/")
MAX_CHARS = int(os.getenv("OZON_MAX_CHARS", "80000"))
RETRY_MAX = int(os.getenv("OZON_RETRY_MAX", "3"))

HERE = Path(__file__).resolve().parent
ENDPOINTS: dict[str, dict] = {}
for ep in json.loads((HERE / "endpoints.json").read_text(encoding="utf-8")):
    ENDPOINTS[f'{ep["method"]} {ep["path"]}'] = ep

_state: dict[str, Any] = {"client": None}


def _client() -> httpx.AsyncClient:
    # клиенет живёт на весь процесс: если lifespan текущей MCP-сессии его закрыл,
    # пересоздаём при следующем обращении (сессии FastMCP в streamable-http
    # завершаются по idle-таймауту и забирают клиент с собой)
    if _state["client"] is None or getattr(_state["client"], "is_closed", False):
        _state["client"] = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=httpx.Timeout(120.0),
            headers={
                "Client-Id": os.environ.get("OZON_CLIENT_ID", ""),
                "Api-Key": os.environ.get("OZON_API_KEY", ""),
                "Content-Type": "application/json",
            },
        )
    return _state["client"]


async def _call(path: str, payload: dict | None = None) -> Any:
    """POST к Ozon Seller API с повторами на 429 и понятными ошибками."""
    client = _client()
    for attempt in range(RETRY_MAX + 1):
        try:
            resp = await client.post(path, json=payload if payload is not None else {})
        except RuntimeError as e:
            if "client has been closed" in str(e) and attempt < RETRY_MAX:
                _state["client"] = None
                client = _client()
                continue
            raise RuntimeError(f"Ошибка сети при запросе {path}: {e!r}")
        except httpx.HTTPError as e:
            raise RuntimeError(f"Ошибка сети при запросе {path}: {e!r}")
        if resp.status_code == 429 and attempt < RETRY_MAX:
            wait = float(resp.headers.get("Retry-After", "2") or 2)
            await asyncio.sleep(min(wait, 30.0))
            continue
        break
    if resp.status_code in (401, 403):
        try:
            body = resp.json()
        except Exception:
            body = resp.text[:500]
        raise RuntimeError(
            f"HTTP {resp.status_code} от {path}. Проверьте OZON_CLIENT_ID и OZON_API_KEY "
            f"(ключ должен быть активен, у владельца ключа роль администратора и scope «API ключи» "
            f"и «Продавец»). Ответ: {body}"
        )
    if resp.status_code == 404:
        raise RuntimeError(f"Метод {path} вернул 404. Такой путь есть в справочнике endpoints.json?")
    if resp.status_code >= 400:
        try:
            body = resp.json()
        except Exception:
            body = resp.text[:2000]
        raise RuntimeError(f"HTTP {resp.status_code} от {path}: {body}")
    if not resp.content:
        return {"status": "ok", "note": "пустой ответ"}
    return resp.json()


def _fmt(data: Any) -> str:
    out = json.dumps(data, ensure_ascii=False, indent=1)
    if len(out) > MAX_CHARS:
        out = out[:MAX_CHARS] + f"\n\n... [ОТВЕТ ОБРЕЗАН: {len(out)} символов, лимит {MAX_CHARS}]. Сузьте выборку или paginate."
    return out


def _dates(days: int = 30) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), now.strftime("%Y-%m-%dT%H:%M:%S.000Z")


class BearerAuthMiddleware:
    """Требует заголовок Authorization: Bearer <MCP_API_KEY> для всех HTTP-запросов."""

    def __init__(self, app, token: str):
        self.app = app
        self.expected = f"Bearer {token}".encode()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope.get("headers", []))
        supplied = headers.get(b"authorization", b"")
        if not hmac.compare_digest(supplied, self.expected):
            response = JSONResponse({"error": "Unauthorized"}, status_code=401)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


# ==================== сервер ====================

@asynccontextmanager
async def lifespan(_app):
    # NB: в streamable-http этот lifespan отрабатывает на КАЖДУЮ MCP-сессию,
    # поэтому общий httpx-клиент здесь не закрываем — он умрёт вместе с процессом
    yield


_security_kwargs = (
    {"transport_security": TransportSecuritySettings(enable_dns_rebinding_protection=False)}
    if TransportSecuritySettings is not None
    else {}
)
mcp = FastMCP(
    "ozon-seller",
    **_security_kwargs,
    instructions=(
        "Сервер Ozon Seller API. Инструменты read-only безопасны; инструменты, меняющие данные, "
        "помечены в описании [ИЗМЕНЯЕТ ДАННЫЕ] — подтверждайте изменения у пользователя перед вызовом. "
        "Для любого метода из справочника endpoints.json есть универсальный инструмент ozon_api_call."
    ),
    lifespan=lifespan,
)

# -------------------- информация о магазине --------------------

@mcp.tool()
async def seller_info() -> str:
    """Информация о кабинете продавца (v1/seller/info)."""
    return _fmt(await _call("/v1/seller/info"))


@mcp.tool()
async def seller_rating_summary() -> str:
    """Текущие рейтинги продавца (v1/rating/summary)."""
    return _fmt(await _call("/v1/rating/summary"))


# -------------------- товары --------------------

@mcp.tool()
async def products_list(last_id: str = "", offer_ids: Optional[list[str]] = None,
                        product_ids: Optional[list[int]] = None,
                        visibility: str = "ALL") -> str:
    """Список товаров (v3/product/list). Повторяйте вызовы с last_id из ответа, пока has_next=true."""
    body: dict[str, Any] = {"limit": 1000, "visibility": visibility}
    if last_id:
        body["last_id"] = last_id
    for k, v in (("offer_id", offer_ids), ("product_id", product_ids)):
        if v:
            body[k] = v
    return _fmt(await _call("/v3/product/list", body))


@mcp.tool()
async def product_info(product_ids: Optional[list[int]] = None, skus: Optional[list[int]] = None,
                       offer_ids: Optional[list[str]] = None) -> str:
    """Подробная информация о товарах по их идентификаторам (v3/product/info/list)."""
    f: dict[str, Any] = {}
    if product_ids: f["product_id"] = product_ids
    if skus: f["sku"] = skus
    if offer_ids: f["offer_id"] = offer_ids
    return _fmt(await _call("/v3/product/info/list", {"filter": f}))


@mcp.tool()
async def product_attributes(skus: Optional[list[int]] = None,
                             product_id: int = 0) -> str:
    """Характеристики товаров (v4/product/info/attributes). Передайте skus (список SKU) или один product_id."""
    fl: dict[str, Any] = {"limit": 1000}
    if skus:
        fl["filter"] = {"sku": skus}
    elif product_id:
        fl["filter"] = {"product_id": [product_id]}
    else:
        return "Передайте skus или product_id."
    return _fmt(await _call("/v4/product/info/attributes", fl))


# -------------------- цены и остатки --------------------

@mcp.tool()
async def product_prices(offer_ids: Optional[list[str]] = None,
                         product_ids: Optional[list[int]] = None,
                         last_id: str = "") -> str:
    """Цены товаров: цена, старая цена, маркет, доступность (v5/product/info/prices)."""
    f: dict[str, Any] = {"limit": 1000, "visibility": "ALL"}
    if last_id: f["last_id"] = last_id
    if offer_ids: f["offer_id"] = offer_ids
    if product_ids: f["product_id"] = product_ids
    return _fmt(await _call("/v5/product/info/prices", {"filter": f}))


@mcp.tool()
async def product_stocks(skus: list[int]) -> str:
    """Остатки товаров по SKU (v4/product/info/stocks): available, reserved, concealed и др."""
    return _fmt(await _call("/v4/product/info/stocks", {"filter": {"sku": skus}}))


@mcp.tool()
async def stocks_by_warehouse_fbo(skus: list[int]) -> str:
    """Остатки FBO по складам Ozon для SKU (v1/product/info/stocks-by-warehouse/fbo)."""
    return _fmt(await _call("/v1/product/info/stocks-by-warehouse/fbo", {"skus": skus}))


@mcp.tool()
async def update_stocks(stocks: list[dict]) -> str:
    """[ИЗМЕНЯЕТ ДАННЫЕ] Обновить остатки товаров (v2/products/stocks).
    Каждый элемент: {"offer_id": str, "product_id": int, "stock": int}."""
    return _fmt(await _call("/v2/products/stocks", {"stocks": stocks}))


@mcp.tool()
async def update_prices(prices: list[dict]) -> str:
    """[ИЗМЕНЯЕТ ДАННЫЕ] Обновить цены (v1/product/import/prices).
    Каждый элемент: {"offer_id"/"product_id", "old_price" (зачёркнутая, в копейках), "price" (в копейках),
    "currency_code": "RUB"}. 100 = 1 рубль."""
    return _fmt(await _call("/v1/product/import/prices", {"prices": prices}))


# -------------------- отправления --------------------

@mcp.tool()
async def fbo_postings_list(days: int = 7, limit: int = 100, last_id: str = "",
                            statuses: Optional[list[str]] = None) -> str:
    """Список отправлений FBO (v3/posting/fbo/list). statuses: awaiting_packaging, awaiting_deliver,
    delivering, delivered, cancelled и т.п. Пусто — все."""
    since, to = _dates(days)
    body: dict[str, Any] = {"limit": max(1, min(limit, 1000)), "with": {"analytics_data": True, "financial_data": False}}
    if last_id: body["last_id"] = last_id
    body["filter"] = {"since": since, "to": to}
    if statuses:
        body["filter"]["status"] = statuses
    return _fmt(await _call("/v3/posting/fbo/list", body))


@mcp.tool()
async def fbs_postings_list(days: int = 7, limit: int = 100, last_id: str = "",
                            statuses: Optional[list[str]] = None) -> str:
    """Список отправлений FBS (v4/posting/fbs/list). statuses: awaiting_packaging, awaiting_deliver,
    delivering, delivered, cancelled и т.п. Пусто — все."""
    since, to = _dates(days)
    body: dict[str, Any] = {"limit": max(1, min(limit, 1000)), "with": {"analytics_data": True, "financial_data": False}}
    if last_id: body["last_id"] = last_id
    body["filter"] = {"since": since, "to": to}
    if statuses:
        body["filter"]["status"] = statuses
    return _fmt(await _call("/v4/posting/fbs/list", body))


@mcp.tool()
async def fbs_ship(postings: list[dict]) -> str:
    """[ИЗМЕНЯЕТ ДАННЫЕ] Собрать отправления FBS — перевести в awaiting_deliver (v4/posting/fbs/ship).
    Каждый элемент: {"posting_number": str, "products": [{"sku": int, "quantity": int, "price": str?}]}."""
    return _fmt(await _call("/v4/posting/fbs/ship", {"packages": postings}))


@mcp.tool()
async def posting_info(posting_number: str) -> str:
    """Информация об отправлении по номеру (v3/posting/fbs/get). Работает и для FBO-номеров."""
    return _fmt(await _call("/v3/posting/fbs/get", {"posting_number": posting_number}))


# -------------------- финансы --------------------

@mcp.tool()
async def finance_totals(days: int = 7) -> str:
    """Суммы транзакций за последние N дней (v3/finance/transaction/totals): продажи, комиссии, услуги."""
    since, to = _dates(days)
    return _fmt(await _call("/v3/finance/transaction/totals",
                            {"date": {"from": since, "to": to}}))


@mcp.tool()
async def finance_transactions(days: int = 7, operation_type: str = "", page: int = 1, limit: int = 1000) -> str:
    """Список транзакций за последние N дней (v3/finance/transaction/list). operation_type — например
    OperationAmazonRossii, OperationLogoCommission; пусто — все."""
    since, to = _dates(days)
    f: dict[str, Any] = {"date": {"from": since, "to": to}, "page": max(1, page), "page_size": max(1, min(limit, 1000))}
    if operation_type:
        f["operation_type"] = [operation_type]
    return _fmt(await _call("/v3/finance/transaction/list", {"filter": f}))


@mcp.tool()
async def finance_balance() -> str:
    """Баланс счёта продавца (v1/finance/balance)."""
    return _fmt(await _call("/v1/finance/balance", {}))


# -------------------- аналитика --------------------

@mcp.tool()
async def analytics_data(date_from: str, date_to: str, metrics: list[str],
                         dimensions: Optional[list[str]] = None, limit: int = 100,
                         sorts: Optional[list[dict]] = None, filters: Optional[list[dict]] = None) -> str:
    """Данные аналитики за период (v1/analytics/data).
    Пример: metrics=["ordered_units","revenue"], dimensions=["day","sku"], date_from/date_to в формате YYYY-MM-DD.
    Популярные метрики: revenue, ordered_units, ordered_amount, hits_view, hits_view_search, position_query,
    sell_rate_stock_pct, available_stock_amount. Размерности: day, week, month, sku, cluster_name."""
    body: dict[str, Any] = {"date_from": date_from, "date_to": date_to, "metrics": metrics,
                            "limit": max(1, min(limit, 1000)), "offset": 0}
    if dimensions: body["dimension"] = dimensions
    if sorts: body["sorts"] = sorts
    if filters: body["filters"] = filters
    return _fmt(await _call("/v1/analytics/data", body))


@mcp.tool()
async def stocks_analytics(limit: int = 100, last_id: str = "") -> str:
    """Отчёт по остаткам и товарам на складах Ozon (v2/analytics/stock_on_warehouses)."""
    body: dict[str, Any] = {"limit": max(1, min(limit, 1000)), "offset": 0}
    if last_id: body["last_id"] = last_id
    return _fmt(await _call("/v2/analytics/stock_on_warehouses", body))


# -------------------- возвраты, отзывы --------------------

@mcp.tool()
async def returns_list(days: int = 30, limit: int = 200) -> str:
    """Информация о возвратах FBO и FBS (v1/returns/list)."""
    since, to = _dates(days)
    return _fmt(await _call("/v1/returns/list", {"filter": {"since": since, "to": to, "limit": min(limit, 1000)}}))


@mcp.tool()
async def reviews_list(status: str = "", limit: int = 50) -> str:
    """Список отзывов (v2/review/list). status: UNREAD, NOT_COMMENTED, ALL или пусто."""
    body: dict[str, Any] = {"limit": max(1, min(limit, 100)), "offset": 0}
    if status:
        body["filter"] = {"status": [status]}
    return _fmt(await _call("/v2/review/list", body))


# -------------------- склады, кластеры, поставки FBO --------------------

@mcp.tool()
async def warehouse_list() -> str:
    """Список складов продавца и Ozon (v2/warehouse/list)."""
    return _fmt(await _call("/v2/warehouse/list", {}))


@mcp.tool()
async def cluster_list() -> str:
    """Информация о макролокальных кластерах и складах для поставок FBO (v2/cluster/list)."""
    return _fmt(await _call("/v2/cluster/list", {}))


@mcp.tool()
async def supply_orders_list(status: str = "") -> str:
    """Список заявок на поставку на склад Ozon (v3/supply-order/list). status: например CREATED,
    IN_PROGRES, ARRIVED, CLOSED; пусто — все."""
    body: dict[str, Any] = {"filter": {"kind": "DIRECT"}, "limit": 100}
    if status:
        body["filter"]["status"] = status
    return _fmt(await _call("/v3/supply-order/list", body))


@mcp.tool()
async def supply_order_details(supply_order_id: str) -> str:
    """Подробная информация о заявке на поставку (v1/supply-order/details)."""
    return _fmt(await _call("/v1/supply-order/details", {"supply_order_id": supply_order_id}))


@mcp.tool()
async def supply_draft_create(warehouse_ids: list[int], items: list[dict],
                              supply_type: str = "DIRECT") -> str:
    """[ИЗМЕНЯЕТ ДАННЫЕ] Создать черновик заявки на поставку (v1/draft/direct/create для DIRECT,
    v1/draft/crossdock/create для CROSSDOCK).
    items: [{"sku": int, "quantity": int, "target_warehouse_ids": [int]}]. warehouse_ids — склады-получатели
    из cluster_list. Возвращает draft_id — используйте его в supply_draft_info."""
    body = {"type": supply_type, "warehouses": [{"warehouse_id": w} for w in warehouse_ids],
            "items": [{"sku": i.get("sku"), "quantity": i.get("quantity", 1),
                       "target_warehouse_ids": i.get("target_warehouse_ids", warehouse_ids)} for i in items]}
    path = "/v1/draft/crossdock/create" if supply_type == "CROSSDOCK" else "/v1/draft/direct/create"
    return _fmt(await _call(path, body))


@mcp.tool()
async def supply_draft_info(draft_id: str) -> str:
    """Информация о черновике заявки на поставку (v2/draft/create/info)."""
    return _fmt(await _call("/v2/draft/create/info", {"draft_id": draft_id}))


# -------------------- акции и промо --------------------

@mcp.tool()
async def actions_list() -> str:
    """Список акций Ozon (v1/actions, GET)."""
    return _fmt(await _call("/v1/actions"))


@mcp.tool()
async def seller_actions_list() -> str:
    """Список акций, созданных продавцом (v1/seller-actions/list)."""
    return _fmt(await _call("/v1/seller-actions/list", {}))


# -------------------- чаты, категории --------------------

@mcp.tool()
async def chats_list(limit: int = 50) -> str:
    """Список чатов с покупателями (v3/chat/list)."""
    return _fmt(await _call("/v3/chat/list", {"filter": {"limit": max(1, min(limit, 100))}}))


@mcp.tool()
async def chat_history(chat_id: str, limit: int = 50) -> str:
    """История чата (v3/chat/history)."""
    return _fmt(await _call("/v3/chat/history", {"filter": {"chat_id": chat_id, "limit": max(1, min(limit, 1000))}}))


@mcp.tool()
async def category_tree(category_id: int = 0, type_name: str = "") -> str:
    """Дерево категорий и типов товаров (v1/description-category/tree). category_id=0 — корень."""
    body: dict[str, Any] = {"language": "RU"}
    if category_id: body["category_id"] = [category_id]
    if type_name: body["type_name"] = [type_name]
    return _fmt(await _call("/v1/description-category/tree", body))


@mcp.tool()
async def category_attributes(category_id: int, type_name: str) -> str:
    """Список характеристик категории для создания товара (v1/description-category/attribute).
    type_name — точное название типа из category_tree."""
    return _fmt(await _call("/v1/description-category/attribute",
                            {"category_id": [category_id], "type_name": [type_name], "language": "RU"}))


# -------------------- универсальный вызов --------------------

@mcp.tool()
async def ozon_api_call(path: str, payload: Optional[dict] = None, method: str = "POST") -> str:
    """Универсальный вызов любого метода Ozon Seller API из справочника endpoints.json.
    path — точный путь, например "/v2/posting/fbs/get-by-barcode"; method — GET или POST.
    Если метод не найден, вернутся ближайшие совпадения. Внимание: не забывайте, что методы
    вида /v1/product/import, /v2/products/stocks и другие меняют данные."""
    key = f"{method.upper()} {path}"
    if key not in ENDPOINTS:
        candidates = [k for k in ENDPOINTS if path.split('/')[-1].lower() in k.lower()]
        close = difflib.get_close_matches(key, list(ENDPOINTS), n=5, cutoff=0.4)
        pool = sorted(set(candidates) | set(close))[:10] or \
               [k for k in list(ENDPOINTS)[:10]]
        return f"Метод не найден: {key}. Возможные совпадения:\n" + "\n".join(pool)
    data = await _call(path, payload)
    return _fmt(data)


@mcp.tool()
async def find_endpoint(query: str) -> str:
    """Найти подходящие методы API по ключевому слову (русское или английское название, путь).
    Примеры: «этикетка», «billing», «cluster», «act», «salary»."""
    q = query.lower().strip()
    res = [f'{e["method"]} {e["path"]} — {e["summary"]}' + (" [BETA]" if e["beta"] else "")
           for e in ENDPOINTS.values()
           if q in e["path"].lower() or q in e["summary"].lower() or q in e["tag"].lower()]
    res = res[:30] or ["Ничего не найдено — попробуйте другое слово или путь, например fbs, цены, warehouse"]
    return "\n".join(res)


# -------------------- main --------------------

def _validate_env() -> None:
    missing = [k for k in ("OZON_CLIENT_ID", "OZON_API_KEY") if not os.environ.get(k)]
    if missing:
        print(f"Не заданы переменные окружения: {', '.join(missing)}. "
              "Получите API-ключ в личном кабинете Ozon: Настройки → API-ключи.", file=sys.stderr)
        sys.exit(1)


async def _check() -> None:
    """Проверить ключи и связь с Ozon: реальный вызов /v1/seller/info."""
    try:
        data = await _call("/v1/seller/info")
    except Exception as e:
        print(f"ОШИБКА: {e}", file=sys.stderr)
        sys.exit(1)
    print("Ozon Seller API отвечает. Данные кабинета:")
    print(json.dumps(data, ensure_ascii=False, indent=1)[:800])
    print("Ключи и связь в порядке — сервер готов к работе.")


def _arg(name: str, args: list[str], default: str) -> str:
    return args[args.index(name) + 1] if name in args else default


def main() -> None:
    args = sys.argv[1:]

    if "--check" in args:
        _validate_env()
        asyncio.run(_check())
        return

    transport = _arg("--transport", args, "stdio")
    if transport == "stdio":
        _validate_env()
        mcp.run(transport="stdio")
        return

    _validate_env()
    token = os.environ.get("MCP_API_KEY")
    if not token:
        print("Для HTTP-транспорта обязательна переменная MCP_API_KEY — Bearer-токен, "
              "которым клиенты будут авторизоваться на сервере. Для stdio он не нужен.",
              file=sys.stderr)
        sys.exit(1)

    mcp.settings.host = _arg("--host", args, "0.0.0.0")
    mcp.settings.port = int(_arg("--port", args, "8000"))

    import uvicorn
    if transport in ("streamable-http", "streamable_http"):
        app = BearerAuthMiddleware(mcp.streamable_http_app(), token)
    elif transport == "sse":
        app = BearerAuthMiddleware(mcp.sse_app(), token)
    else:
        print(f"Неизвестный транспорт: {transport}. Доступны: stdio, streamable-http, sse.",
              file=sys.stderr)
        sys.exit(1)

    print(f"MCP-сервер Ozon: http://{mcp.settings.host}:{mcp.settings.port}/mcp "
          f"(Bearer-токен обязателен)")
    uvicorn.run(app, host=mcp.settings.host, port=mcp.settings.port, log_level="info")


if __name__ == "__main__":
    main()
