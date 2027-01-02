"""MCP-сервер для Ozon Seller API (v3.28).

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
import re
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional, Union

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
# Пути, для которых голый 404 без тела по опыту означает блокировку метода на стороне
# Ozon (недоступен тариф/подписка/права ключа). Ozon при этом не возвращает тело ответа,
# поэтому точную причину по самому ответу определить нельзя — подсказка ниже лишь гипотеза.
# Список расширяется по мере обнаружения.
TARIFF_404_HINTS: dict[str, str] = {
    "/v3/finance/transaction/totals": "Финансовые транзакции обычно недоступны при работе по НПД.",
    "/v3/finance/transaction/list": "Финансовые транзакции обычно недоступны при работе по НПД.",
}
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


async def _call(path: str, payload: dict | None = None, method: str = "POST") -> Any:
    """Вызов Ozon Seller API (POST или GET) с повторами на 429 и понятными ошибками."""
    method = method.upper()
    client = _client()
    for attempt in range(RETRY_MAX + 1):
        try:
            if method == "GET":
                resp = await client.get(path)
            else:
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
        note = (" ВОЗМОЖНАЯ БЛОКИРОВКА: 403 также может означать, что метод недоступен на вашем тарифе"
                " или роли ключа — проверьте подписку и роли API-ключа в кабинете.") \
            if resp.status_code == 403 else ""
        sub_note = ""
        if resp.status_code == 403 and isinstance(body, dict):
            msg_text = str(body.get("message", ""))
            if "Premium plus subscription" in msg_text:
                sub_note = " ТРЕБУЕТСЯ ПОДПИСКА Ozon Premium Plus — метод недоступен на текущем тарифе."
            elif "not available with existing subscription" in msg_text:
                sub_note = " ТРЕБУЕТСЯ ПОДПИСКА Ozon Premium — метод недоступен на текущей подписке."
        raise RuntimeError(
            f"HTTP {resp.status_code} от {path}. Проверьте OZON_CLIENT_ID и OZON_API_KEY "
            f"(ключ должен быть активен, у владельца ключа роль администратора и scope «API ключи» "
            f"и «Продавец»).{note}{sub_note} Ответ: {body}"
        )
    if resp.status_code == 404:
        if f"POST {path}" in ENDPOINTS or f"GET {path}" in ENDPOINTS:
            body_text = resp.text.strip()[:2000] if resp.content else ""
            if body_text:
                # Ozon вернул структурированную ошибку (например, «not found») — показываем её
                # как есть: это обычная семантика 404, а не блокировка тарифа.
                raise RuntimeError(f"HTTP 404 от {path}: {body_text}")
            extra = TARIFF_404_HINTS.get(path, "")
            msg = (f"HTTP 404 от {path}. Ozon вернул 404 без тела ответа. Обычно это блокировка"
                   f" метода на стороне Ozon: недоступен тариф/подписка/права ключа (частый пример —"
                   f" финансовые методы при НПД). Но точную причину по пустому 404 определить нельзя —"
                   f" проверьте подписку и роли API-ключа в кабинете.")
            if extra:
                msg = f"{msg} Важное замечание для этого метода: {extra}"
            raise RuntimeError(msg)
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


def _id_list(v: Any, name: str = "") -> list[int]:
    """Приводит параметр-идентификаторы к списку int.

    Принимает: int/float (одно значение), строку с запятыми/точкой с запятой/
    пробелами, список или кортеж из int/str (строки-числа тоже ок).
    Нужен, чтобы платформа/клиент не падали на anyOf-валидации массивов целых:
    любое разумное представление валидируется и нормализуется здесь."""
    if v is None or v == "":
        return []
    if isinstance(v, bool):
        raise ValueError(f"{name}: ожидался список идентификаторов, получено bool")
    if isinstance(v, (int, float)):
        return [int(v)]
    if isinstance(v, str):
        parts = [p for p in re.split(r"[,;\s]+", v.strip()) if p]
        out: list[int] = []
        for x in parts:
            try:
                out.append(int(float(x)))
            except ValueError:
                raise ValueError(f"{name}: не могу разобрать идентификатор {x!r}") from None
        return out
    if isinstance(v, (list, tuple)):
        out: list[int] = []
        for x in v:
            if isinstance(x, bool):
                raise ValueError(f"{name}: элемент {x!r} не похож на идентификатор")
            if isinstance(x, (int, float)):
                out.append(int(x))
            elif isinstance(x, str):
                if x.strip():
                    try:
                        out.append(int(float(x.strip())))
                    except ValueError:
                        raise ValueError(f"{name}: не могу разобрать идентификатор {x!r}") from None
            else:
                raise ValueError(f"{name}: элемент {x!r} не похож на идентификатор")
        return out
    raise ValueError(f"{name}: ожидался список идентификаторов, получено {type(v).__name__}")


def _str_list(v: Any, name: str = "") -> list[str]:
    """Приводит параметр-идентификаторы (UUID, bundle_id) к списку str.

    Принимает: строку (одно значение или с запятыми/точкой с запятой/пробелами),
    список или кортеж из str/int/float. Для платформы параметры-списки строк безопасны."""
    if v is None or v == "":
        return []
    if isinstance(v, bool):
        raise ValueError(f"{name}: ожидался список идентификаторов, получено bool")
    if isinstance(v, (int, float)):
        return [str(int(v))]
    if isinstance(v, str):
        return [p for p in re.split(r"[,;\s]+", v.strip()) if p]
    if isinstance(v, (list, tuple)):
        out: list[str] = []
        for x in v:
            if isinstance(x, bool):
                raise ValueError(f"{name}: элемент {x!r} не похож на идентификатор")
            if isinstance(x, (int, float)):
                out.append(str(int(x)))
            elif isinstance(x, str) and x.strip():
                out.append(x.strip())
            else:
                raise ValueError(f"{name}: не могу разобрать элемент {x!r}")
        return out
    raise ValueError(f"{name}: ожидался список идентификаторов, получено {type(v).__name__}")


def _dates(days: int = 30) -> tuple[str, str]:
    now = datetime.now(timezone.utc)
    return (now - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.000Z"), now.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _day_dates(days: int = 30) -> tuple[str, str]:
    """Даты в формате YYYY-MM-DD без времени — для API, требующих только дату (finance/balance и т.п.)."""
    now = datetime.now(timezone.utc)
    return (now - timedelta(days=days)).strftime("%Y-%m-%d"), now.strftime("%Y-%m-%d")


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
                        product_ids: Optional[Union[int, str, list[str]]] = None,
                        visibility: str = "ALL") -> str:
    """Список товаров (v3/product/list). Повторяйте вызовы с last_id из ответа, пока has_next=true.
    product_ids можно передавать числом, строкой с запятыми или списком строк (массивы целых платформа не валидирует; в списке допустимы только строки) — сервер сам приведёт к нужному виду."""
    body: dict[str, Any] = {"limit": 1000}
    f: dict[str, Any] = {"visibility": visibility}
    if last_id:
        body["last_id"] = last_id
    if offer_ids:
        f["offer_id"] = offer_ids
    ids = _id_list(product_ids, "product_ids")
    if ids:
        f["product_id"] = ids
    body["filter"] = f
    return _fmt(await _call("/v3/product/list", body))


@mcp.tool()
async def product_info(product_ids: Optional[Union[int, str, list[str]]] = None,
                       skus: Optional[Union[int, str, list[str]]] = None,
                       offer_ids: Optional[list[str]] = None) -> str:
    """Подробная информация о товарах по их идентификаторам (v3/product/info/list).
    product_ids/skus можно передавать числом, строкой с запятыми или списком строк (массивы целых платформа не валидирует; в списке допустимы только строки) — сервер сам приведёт к нужному виду."""
    body: dict[str, Any] = {}
    pids = _id_list(product_ids, "product_ids")
    sks = _id_list(skus, "skus")
    if pids: body["product_id"] = pids
    if sks: body["sku"] = sks
    if offer_ids: body["offer_id"] = offer_ids
    return _fmt(await _call("/v3/product/info/list", body))


@mcp.tool()
async def product_attributes(skus: Optional[Union[int, str, list[str]]] = None,
                             product_id: int = 0) -> str:
    """Характеристики товаров (v4/product/info/attributes). Передайте skus (число, строка с запятыми или список SKU) или один product_id."""
    fl: dict[str, Any] = {"limit": 1000}
    sks = _id_list(skus, "skus")
    if sks:
        fl["filter"] = {"sku": sks}
    elif product_id:
        fl["filter"] = {"product_id": [product_id]}
    else:
        return "Передайте skus или product_id."
    return _fmt(await _call("/v4/product/info/attributes", fl))


# -------------------- цены и остатки --------------------

@mcp.tool()
async def product_prices(offer_ids: Optional[list[str]] = None,
                         product_ids: Optional[Union[int, str, list[str]]] = None,
                         last_id: str = "") -> str:
    """Цены товаров: цена, старая цена, маркет, доступность (v5/product/info/prices).
    Пагинация: передавайте cursor из ответа. product_ids — число, строка с запятыми или список."""
    f: dict[str, Any] = {"visibility": "ALL"}
    if offer_ids: f["offer_id"] = offer_ids
    pids = _id_list(product_ids, "product_ids")
    if pids: f["product_id"] = pids
    body: dict[str, Any] = {"limit": 1000, "filter": f}
    if last_id:
        body["cursor"] = last_id
    return _fmt(await _call("/v5/product/info/prices", body))


@mcp.tool()
async def product_stocks(offer_ids: Optional[list[str]] = None,
                         product_ids: Optional[Union[int, str, list[str]]] = None,
                         visibility: str = "ALL", limit: int = 1000, cursor: str = "") -> str:
    """Остатки товаров (v4/product/info/stocks): available, reserved, concealed и др.
    Укажите offer_ids и/или product_ids. product_ids — число, строка с запятыми или список строк (массивы целых платформа не валидирует; в списке допустимы только строки) — сервер сам приведёт к нужному виду.
    visibility: ALL/VISIBLE/INVISIBLE/EMPTY_STOCK/ARCHIVED и др.
    Пагинация: передавайте cursor из ответа, пока has_next=true."""
    f: dict[str, Any] = {"visibility": visibility}
    if offer_ids: f["offer_id"] = offer_ids
    pids = _id_list(product_ids, "product_ids")
    if pids: f["product_id"] = pids
    body: dict[str, Any] = {"limit": max(1, min(limit, 1000)), "filter": f}
    if cursor:
        body["cursor"] = cursor
    return _fmt(await _call("/v4/product/info/stocks", body))


@mcp.tool()
async def stocks_by_warehouse_fbo(skus: Union[int, str, list[str]]) -> str:
    """Остатки FBO по складам Ozon для SKU (v1/product/info/stocks-by-warehouse/fbo).
    skus — число, строка с запятыми или список строк (массивы целых платформа не валидирует; в списке допустимы только строки) — сервер сам приведёт к нужному виду.
    Пагинация: передавайте cursor из ответа."""
    return _fmt(await _call("/v1/product/info/stocks-by-warehouse/fbo", {"limit": 1000, "skus": _id_list(skus, "skus")}))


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

def _postings_body(days: int, limit: int, cursor: str, statuses, direction: str = "ASC") -> dict:
    since, to = _dates(days)
    body: dict[str, Any] = {
        "limit": max(1, min(limit, 1000)),
        "sort_dir": direction if direction.upper() in ("ASC", "DESC") else "ASC",
        "with": {"analytics_data": True, "financial_data": False},
    }
    # v3/posting/fbo/list и v4/posting/fbs/list используют курсорную пагинацию:
    # значение из ответа передаём обратно в поле "cursor"; сортировка — sort_dir,
    # фильтр статусов — statuses (массив)
    if cursor:
        body["cursor"] = cursor
    body["filter"] = {"since": since, "to": to}
    if statuses:
        body["filter"]["statuses"] = statuses
    return body


@mcp.tool()
async def fbo_postings_list(days: int = 7, limit: int = 100, cursor: str = "",
                            statuses: Optional[list[str]] = None, sort_dir: str = "ASC") -> str:
    """Список отправлений FBO (v3/posting/fbo/list). statuses: awaiting_packaging, awaiting_deliver,
    delivering, delivered, cancelled и т.п. Пусто — все.
    sort_dir="DESC" вернёт самые свежие первыми. Пагинация: повторяйте вызовы, передавая cursor
    из ответа, пока has_next=true."""
    return _fmt(await _call("/v3/posting/fbo/list", _postings_body(days, limit, cursor, statuses, sort_dir)))


@mcp.tool()
async def fbs_postings_list(days: int = 7, limit: int = 100, cursor: str = "",
                            statuses: Optional[list[str]] = None, sort_dir: str = "ASC") -> str:
    """Список отправлений FBS (v4/posting/fbs/list). statuses: awaiting_packaging, awaiting_deliver,
    delivering, delivered, cancelled и т.п. Пусто — все.
    sort_dir="DESC" вернёт самые свежие первыми. Пагинация: повторяйте вызовы, передавая cursor
    из ответа, пока has_next=true."""
    return _fmt(await _call("/v4/posting/fbs/list", _postings_body(days, limit, cursor, statuses, sort_dir)))


@mcp.tool()
async def fbs_ship(postings: list[dict]) -> str:
    """[ИЗМЕНЯЕТ ДАННЫЕ] Собрать отправления FBS — перевести в awaiting_deliver (v4/posting/fbs/ship).
    Каждый элемент: {"posting_number": str, "products": [{"product_id": int, "quantity": int}]}
    (product_id берётся из данных отправления) или готовый {"posting_number", "packages": [...]}.
    На каждый элемент выполняется отдельный вызов API (схема требует posting_number на уровне запроса)."""
    out = []
    for p in postings:
        body: dict[str, Any] = {
            "posting_number": p.get("posting_number", ""),
            "packages": p.get("packages") or [{"products": [
                {"product_id": pr.get("product_id", pr.get("sku")),
                 "quantity": int(pr.get("quantity", 1))} for pr in p.get("products", [])]}],
            "with": {"additional_data": True},
        }
        out.append(await _call("/v4/posting/fbs/ship", body))
    return _fmt(out)


@mcp.tool()
async def posting_info(posting_number: str) -> str:
    """Информация об отправлении по номеру (v3/posting/fbs/get). Для FBO-номеров автоматически
    выполняет поиск в /v3/posting/fbo/list по filter.posting_numbers."""
    try:
        return _fmt(await _call("/v3/posting/fbs/get", {"posting_number": posting_number}))
    except RuntimeError as e:
        if "404" not in str(e):
            raise
        since, to = _dates(30)
        fbo = await _call("/v3/posting/fbo/list",
                          {"filter": {"posting_numbers": [posting_number], "since": since, "to": to},
                           "limit": 1, "with": {"analytics_data": True, "financial_data": True}})
        return _fmt(fbo)


# -------------------- финансы --------------------

@mcp.tool()
async def finance_totals(days: int = 7) -> str:
    """Суммы транзакций за последние N дней (v3/finance/transaction/totals): продажи, комиссии, услуги.
    Внимание: при НПД Ozon отвечает 404 — метод недоступен на тарифе (ПРОБЛЕМА В ТАРИФЕ, не баг сервера).
    Замена: finance_balance + отчёт о реализации в кабинете."""
    since, to = _dates(days)
    return _fmt(await _call("/v3/finance/transaction/totals",
                            {"date": {"from": since, "to": to}}))


@mcp.tool()
async def finance_transactions(days: int = 7, operation_type: str = "", page: int = 1, limit: int = 1000) -> str:
    """Список транзакций за последние N дней (v3/finance/transaction/list). operation_type — например
    OperationAmazonRossii, OperationLogoCommission; пусто — все."""
    since, to = _dates(days)
    f: dict[str, Any] = {"date": {"from": since, "to": to}}
    if operation_type:
        f["operation_type"] = [operation_type]
    body: dict[str, Any] = {"filter": f, "page": max(1, page), "page_size": max(1, min(limit, 1000))}
    return _fmt(await _call("/v3/finance/transaction/list", body))


@mcp.tool()
async def finance_balance(days: int = 7) -> str:
    """Баланс счёта продавца (v1/finance/balance) на дату days дней назад (окно не более 30 дней).
    Дата передаётся строго в формате YYYY-MM-DD без времени."""
    from_date, _to = _day_dates(min(max(days, 0), 30))
    return _fmt(await _call("/v1/finance/balance",
                            {"date_from": from_date, "date_to": from_date}))


# -------------------- отчёты и реализация --------------------

@mcp.tool()
async def realization_reports_list(from_date: str, to_date: str, page: int = 1) -> str:
    """Список закрытых отчётов о реализации (v1/report/finance/realization/list, [BETA]).
    from_date/to_date — YYYY-MM-DD, между ними не более 31 дня. Возвращает номера отчётов
    и их периоды; закрывающий отчёт по номеру — realization_report_by_number, позаказный —
    realization_posting_report_by_number, задачи и CSV — reports_list.
    Отчёты формируются по итогам месяца в первые 5 рабочих дней следующего, не позднее 8 числа;
    по данным Ozon for dev формирование идёт несколько раз в месяц, пустой ответ по номеру —
    отчёт за период ещё не сформирован."""
    return _fmt(await _call("/v1/report/finance/realization/list",
                            {"from": from_date, "to": to_date, "page": max(1, page)}))


@mcp.tool()
async def realization_report_by_number(number: str) -> str:
    """[ИЗМЕНЯЕТ ДАННЫЕ] Отчёт о реализации по его номеру (v1/report/finance/realization/number/create).
    number — из realization_reports_list. Возвращает только код задачи; готовый CSV с колонками
    delivery_commission_* и return_commission_* затем через reports_list (поле file у задачи).
    Спорный момент безопасности: метод не меняет товары и деньги — он лишь создаёт задачу
    генерации отчёта на стороне Ozon, но по договорённости помечен изменяющим."""
    return _fmt(await _call("/v1/report/finance/realization/number/create", {"number": number}))


@mcp.tool()
async def reports_list(page: int = 1, page_size: int = 50) -> str:
    """Список задач отчётов со статусами и ссылками на файлы (v1/report/list).
    page_size 1–1000. У задач report_type finance_realization_* со статусом success поле file —
    прямая ссылка на CSV (скачивается обычным HTTP-запросом). Готовность: status=success, error пуст."""
    return _fmt(await _call("/v1/report/list",
                            {"page": max(1, page), "page_size": max(1, min(page_size, 1000))}))


@mcp.tool()
async def realization_posting_report_by_number(number: str) -> str:
    """[ИЗМЕНЯЕТ ДАННЫЕ] Позаказный отчёт о реализации по номеру отчёта
    (v1/report/finance/realization/number/posting/create).
    number — номер отчёта из realization_reports_list. Возвращает код задачи; готовый CSV
    со строками по отправлениям (commission_ratio, seller_price_per_instance,
    delivery_commission_*, return_commission_*) затем через reports_list → file.
    Новая схема Ozon: с 01.11.2026 старый позаказный метод по месяцу/году не возвращает
    отчёты, сформированные после этой даты. Помечен изменяющим по договорённости:
    создаёт задачу отчёта на стороне Ozon, товары и деньги не трогает."""
    return _fmt(await _call("/v1/report/finance/realization/number/posting/create", {"number": number}))


@mcp.tool()
async def realization_by_day_report(day: int, month: int, year: int) -> str:
    """ТРЕБУЕТСЯ ПОДПИСКА Ozon Premium Plus: без неё Ozon отвечает 403
    «Data is available only with a Premium plus subscription» (проверено 02.01.2027).
    Отчёт о реализации товаров за день (v1/finance/realization/by-day).
    day/month/year — дата отчёта; без подписки вызов не пройдёт."""
    return _fmt(await _call("/v1/finance/realization/by-day",
                            {"day": str(day), "month": str(month), "year": str(year)}))


# -------------------- аналитика --------------------

ANALYTICS_DIMENSIONS = ("sku", "spu", "day", "week", "month", "unknownDimension",
                        "year", "category1", "category2", "brand", "modelID", "descriptionType")
ANALYTICS_METRICS = ("revenue", "ordered_units", "unknown_metric",
                     "hits_view_search", "hits_view_pdp", "hits_view",
                     "hits_tocart_search", "hits_tocart_pdp", "hits_tocart",
                     "session_view_search", "session_view_pdp", "session_view",
                     "conv_tocart_search", "conv_tocart_pdp", "conv_tocart",
                     "returns", "cancellations", "delivered_units", "position_category")

@mcp.tool()
async def analytics_data(date_from: str, date_to: str, metrics: list[str],
                         dimensions: Optional[list[str]] = None, limit: int = 100,
                         offset: int = 0, sorts: Optional[list[dict]] = None,
                         filters: Optional[list[dict]] = None) -> str:
    """Данные аналитики за период (v1/analytics/data).
    date_from/date_to — YYYY-MM-DD. dimension — группировка, обязательное поле
    (по умолчанию ["sku"]). Доступные всем: sku, spu, day, week, month;
    только Premium Plus: year, category1, category2, brand, modelID,
    descriptionType. metrics — до 14 штук; доступны всем: revenue (заказано
    на сумму) и ordered_units (заказано товаров); остальные (hits_view,
    hits_tocart, session_view, conv_tocart, returns, cancellations,
    delivered_units, position_category) — только Premium Plus.
    sorts — [{"key": "<метрика>", "order": "ASC|DESC"}]; допустим старый
    ключ by — он пересылается как key. filters — [{"key": "<атрибут из
    dimension/metrics, кроме brand>", "op": "<FilterOp>", "value": "<строка>"}].
    offset — смещение для пагинации (по умолчанию 0)."""
    for name, value in (("date_from", date_from), ("date_to", date_to)):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return f"Ошибка: {name} должен быть датой в формате YYYY-MM-DD (например 2026-12-01), получено {value!r}."
    dims = list(dimensions) if dimensions else ["sku"]
    bad_dims = [d for d in dims if d not in ANALYTICS_DIMENSIONS]
    if bad_dims:
        return ("Ошибка: недопустимые размерности " + ", ".join(bad_dims)
                + ". Доступны: " + ", ".join(ANALYTICS_DIMENSIONS)
                + " (year, category1, category2, brand, modelID, descriptionType — только Premium Plus).")
    if not metrics:
        return "Ошибка: метрики обязательны. Без Premium Plus доступны revenue (заказано на сумму) и ordered_units (заказано товаров)."
    if len(metrics) > 14:
        return f"Ошибка: метрик не может быть больше 14 (передано {len(metrics)})."
    bad_metrics = [m for m in metrics if m not in ANALYTICS_METRICS]
    if bad_metrics:
        return ("Ошибка: недопустимые метрики " + ", ".join(bad_metrics)
                + ". Без Premium Plus доступны только revenue и ordered_units; полный список: "
                + ", ".join(ANALYTICS_METRICS) + ".")
    sort_items: list[dict[str, Any]] = []
    for s in sorts or []:
        if not isinstance(s, dict) or ("by" not in s and "key" not in s):
            return ("Ошибка: каждый элемент sorts — объект с ключом key (метрика, по которой сортируем) "
                    "и order (ASC или DESC), например {\"key\": \"revenue\", \"order\": \"DESC\"}.")
        item = dict(s)
        if "by" in item and "key" not in item:
            item["key"] = item.pop("by")
        order = item.get("order", "ASC")
        if str(order).upper() not in ("ASC", "DESC"):
            return f"Ошибка: order в sorts должен быть ASC или DESC, получено {order!r}."
        item["order"] = str(order).upper()
        sort_items.append(item)
    for f in filters or []:
        if not isinstance(f, dict) or not all(k in f for k in ("key", "op", "value")):
            return ("Ошибка: каждый элемент filters — объект с ключами key, op и value, "
                    "например {\"key\": \"sku\", \"op\": \"EQ\", \"value\": \"6403361006\"}.")
    body: dict[str, Any] = {"date_from": date_from, "date_to": date_to,
                            "dimension": dims, "metrics": list(metrics),
                            "limit": max(1, min(limit, 1000)), "offset": max(0, offset)}
    if sort_items:
        body["sort"] = sort_items
    if filters:
        body["filters"] = filters
    return _fmt(await _call("/v1/analytics/data", body))


LOCAL_SALE_SORT_BY = ("IMPACT_SHARE", "LOCALITY", "OVERPAYMENT_TOTAL", "OVERPAYMENT_NON_LOCAL", "OVERPAYMENT_DELTA")
LOCAL_SALE_REASONS = ("NO_SUPPLIES_TO_CLUSTER", "MISSING_ITEMS_IN_CLUSTER", "FREQUENT_OUT_OF_STOCK")
LOCAL_SALE_SUPPLY_PERIODS = ("ONE_WEEK", "TWO_WEEKS", "FOUR_WEEKS", "EIGHT_WEEKS")


def _local_sale_body(date_from: str, date_to: str, skus, delivery_schema: str,
                     macrolocal_cluster_to_ids, macrolocal_cluster_from_ids,
                     overpayment_reasons, supply_period, limit: int, offset: int,
                     sort_by: str, sort_dir: str, *, require_skus: bool, require_cluster_to: bool):
    """Формирует тело запроса /v1/analytics/local-sale/*; при ошибке параметра возвращает строку-подсказку."""
    for name, val in (("date_from", date_from), ("date_to", date_to)):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", (val or "").strip()):
            return f"{name}: ожидается дата в формате YYYY-MM-DD, получено: {val!r}"
    delivery_schema = (delivery_schema or "ALL").upper()
    if delivery_schema not in ("ALL", "FBO", "FBS"):
        return f"delivery_schema: допустимые значения ALL/FBO/FBS, получено: {delivery_schema!r}"
    sort_dir = (sort_dir or "DESC").upper()
    if sort_dir not in ("ASC", "DESC"):
        return f"sort_dir: допустимые значения ASC/DESC, получено: {sort_dir!r}"
    sort_by = (sort_by or "").upper() or None
    if sort_by and sort_by not in LOCAL_SALE_SORT_BY:
        return f"sort_by: допустимые значения {', '.join(LOCAL_SALE_SORT_BY)}, получено: {sort_by!r}"
    if supply_period:
        supply_period = supply_period.strip().upper()
        if supply_period not in LOCAL_SALE_SUPPLY_PERIODS:
            return (f"supply_period: допустимые значения {', '.join(LOCAL_SALE_SUPPLY_PERIODS)}, "
                    f"получено: {supply_period!r}")
    if overpayment_reasons:
        for reason in overpayment_reasons:
            reason2 = str(reason).strip().upper()
            if reason2 not in LOCAL_SALE_REASONS:
                return (f"overpayment_reasons: допустимые значения {', '.join(LOCAL_SALE_REASONS)}, "
                        f"получено: {reason!r}")
    sku_list = _id_list(skus, "skus")
    cluster_to = _id_list(macrolocal_cluster_to_ids, "macrolocal_cluster_to_ids")
    cluster_from = _id_list(macrolocal_cluster_from_ids, "macrolocal_cluster_from_ids")
    if require_skus and not sku_list:
        return "skus: обязательный параметр — SKU товара (число, строка с запятыми или список строк)."
    if require_cluster_to and not cluster_to:
        return ("macrolocal_cluster_to_ids: обязательный параметр — id кластера доставки "
                "(число, строка с запятыми или список строк; id — из cluster_list).")
    filter_body: dict[str, Any] = {"period": {"from": date_from.strip(), "to": date_to.strip()},
                                   "delivery_schema": delivery_schema}
    if sku_list:
        filter_body["skus"] = [str(s) for s in sku_list]
    if cluster_to:
        filter_body["macrolocal_cluster_to_ids"] = [str(c) for c in cluster_to]
    if cluster_from:
        filter_body["macrolocal_cluster_from_ids"] = [str(c) for c in cluster_from]
    if overpayment_reasons:
        filter_body["overpayment_reasons"] = [str(r).strip().upper() for r in overpayment_reasons]
    if supply_period:
        filter_body["supply_period"] = supply_period
    body: dict[str, Any] = {"filter": filter_body, "limit": max(1, min(limit, 1000)), "offset": max(0, offset)}
    if sort_by:
        body["sort_by"] = sort_by
        body["sort_dir"] = sort_dir
    return body


LOCAL_SALE_DOC = """Локальность продаж по кластерам [BETA]: фактические заказы, индекс локальности и потери —
лучшая замена прогнозным рекомендациям Ozon.
date_from/date_to — YYYY-MM-DD; date_to может быть сегодняшним днём.
Пагинация: offset. sort_by: IMPACT_SHARE/LOCALITY/OVERPAYMENT_TOTAL/OVERPAYMENT_NON_LOCAL/OVERPAYMENT_DELTA;
sort_dir ASC/DESC (по умолчанию DESC). delivery_schema: ALL/FBO/FBS.
В ответе: macrolocal_cluster_to_id (сопоставьте с cluster_list), local_data {local_quantity, total_quantity, index},
impact_share, overpayment {total, delta, non_local}, overpayment_reasons
(NO_SUPPLIES_TO_CLUSTER — не было поставок в кластер; MISSING_ITEMS_IN_CLUSTER; FREQUENT_OUT_OF_STOCK).
cluster id — из cluster_list (поле macrolocal_cluster_id)."""


_DOC_LOCAL_SALE_ITEMS = """Локальность продаж ТОВАРА по кластерам (v1/analytics/local-sale/items-clusters/info) [BETA].
    skus обязателен — список SKU (число, строка с запятыми или список строк; массивы целых
    платформа не валидирует — передавайте строки).
    """ + LOCAL_SALE_DOC


@mcp.tool(description=_DOC_LOCAL_SALE_ITEMS)
async def local_sale_items_clusters(date_from: str, date_to: str,
                                    skus: Optional[Union[int, str, list[str]]] = None,
                                    delivery_schema: str = "ALL",
                                    macrolocal_cluster_to_ids: Optional[Union[int, str, list[str]]] = None,
                                    macrolocal_cluster_from_ids: Optional[Union[int, str, list[str]]] = None,
                                    overpayment_reasons: Optional[list[str]] = None,
                                    supply_period: Optional[str] = None,
                                    limit: int = 100, offset: int = 0,
                                    sort_by: Optional[str] = None, sort_dir: str = "DESC") -> str:
    body = _local_sale_body(date_from, date_to, skus, delivery_schema, macrolocal_cluster_to_ids,
                            macrolocal_cluster_from_ids, overpayment_reasons, supply_period,
                            limit, offset, sort_by, sort_dir, require_skus=True, require_cluster_to=False)
    if isinstance(body, str):
        return body
    return _fmt(await _call("/v1/analytics/local-sale/items-clusters/info", body))


_DOC_LOCAL_SALE_CLUSTERS = """Локальность продаж КЛАСТЕРА (обратный срез: кластер -> товары)
    (v1/analytics/local-sale/clusters-items/info) [BETA].
    macrolocal_cluster_to_ids обязателен — список id кластеров доставки (число, строка с запятыми
    или список строк; массивы целых платформа не валидирует — передавайте строки).
    """ + LOCAL_SALE_DOC


@mcp.tool(description=_DOC_LOCAL_SALE_CLUSTERS)
async def local_sale_clusters_items(date_from: str, date_to: str,
                                    macrolocal_cluster_to_ids: Optional[Union[int, str, list[str]]] = None,
                                    skus: Optional[Union[int, str, list[str]]] = None,
                                    delivery_schema: str = "ALL",
                                    macrolocal_cluster_from_ids: Optional[Union[int, str, list[str]]] = None,
                                    overpayment_reasons: Optional[list[str]] = None,
                                    supply_period: Optional[str] = None,
                                    limit: int = 100, offset: int = 0,
                                    sort_by: Optional[str] = None, sort_dir: str = "DESC") -> str:
    body = _local_sale_body(date_from, date_to, skus, delivery_schema, macrolocal_cluster_to_ids,
                            macrolocal_cluster_from_ids, overpayment_reasons, supply_period,
                            limit, offset, sort_by, sort_dir, require_skus=False, require_cluster_to=True)
    if isinstance(body, str):
        return body
    return _fmt(await _call("/v1/analytics/local-sale/clusters-items/info", body))


@mcp.tool()
async def stocks_analytics(limit: int = 100, offset: int = 0) -> str:
    """Отчёт по остаткам и товарам на складах Ozon (v2/analytics/stock_on_warehouses).
    Пагинация через offset (смещение), складов много — увеличивайте offset пачками."""
    return _fmt(await _call("/v2/analytics/stock_on_warehouses",
                            {"limit": max(1, min(limit, 1000)), "offset": max(0, offset)}))


# -------------------- возвраты, отзывы --------------------

@mcp.tool()
async def returns_list(days: int = 30, limit: int = 200, last_id: int = 0) -> str:
    """Информация о возвратах FBO и FBS (v1/returns/list). Пагинация: last_id (целое число)."""
    since, to = _dates(days)
    body: dict[str, Any] = {"limit": max(1, min(limit, 1000)),
                            "filter": {"logistic_return_date": {"time_from": since, "time_to": to}}}
    if last_id:
        body["last_id"] = last_id
    return _fmt(await _call("/v1/returns/list", body))


@mcp.tool()
async def reviews_list(status: str = "ALL", limit: int = 50, last_id: str = "", sort_dir: str = "ASC") -> str:
    """Список отзывов (v2/review/list). status: ALL, NEW, VIEWED, PROCESSED. limit 20–100.
    Пагинация: передавайте last_id из ответа, пока has_next=true.
    ТРЕБУЕТСЯ ПОДПИСКА Ozon Premium: без неё Ozon отвечает 403
    «not available with existing subscription» (проверено 31.12.2026; то же у v1/review/list)."""
    body: dict[str, Any] = {"limit": max(20, min(limit, 100)),
                            "filters": {"status": status if status else "ALL"},
                            "sort_dir": sort_dir}
    if last_id:
        body["last_id"] = last_id
    return _fmt(await _call("/v2/review/list", body))


@mcp.tool()
async def review_count() -> str:
    """ТРЕБУЕТСЯ ПОДПИСКА Ozon Premium: без неё Ozon отвечает 403
    «not available with existing subscription» (проверено 31.12.2026).
    Количество отзывов по статусам (v2/review/count). На тарифе без Premium недоступен."""
    return _fmt(await _call("/v2/review/count"))


# -------------------- склады, кластеры, поставки FBO --------------------

@mcp.tool()
async def warehouse_list(cursor: str = "") -> str:
    """Список складов продавца и Ozon (v2/warehouse/list). Пагинация: передавайте cursor из ответа."""
    body: dict[str, Any] = {"limit": 200}
    if cursor:
        body["cursor"] = cursor
    return _fmt(await _call("/v2/warehouse/list", body))


@mcp.tool()
async def cluster_list() -> str:
    """Информация о макролокальных кластерах и складах для поставок FBO (v2/cluster/list)."""
    return _fmt(await _call("/v2/cluster/list", {}))


@mcp.tool()
async def available_warehouses() -> str:
    """Список складов Ozon, доступных для поставок FBO, с расписанием мощностей
    по неделям (v1/supplier/available_warehouses). Только чтение."""
    return _fmt(await _call("/v1/supplier/available_warehouses", None, method="GET"))

SUPPLY_ORDER_ACTIVE_STATES = ["DATA_FILLING", "READY_TO_SUPPLY", "ACCEPTED_AT_SUPPLY_WAREHOUSE",
                              "IN_TRANSIT", "ACCEPTANCE_AT_STORAGE_WAREHOUSE"]


@mcp.tool()
async def supply_orders_list(states: Optional[list[str]] = None, sort_by: str = "ORDER_STATE_UPDATED_AT",
                             sort_dir: str = "DESC", limit: int = 20, last_id: str = "") -> str:
    """Список заявок на поставку на склад Ozon (v3/supply-order/list). states — обязателен, по умолчанию
    активные стадии: DATA_FILLING, READY_TO_SUPPLY, ACCEPTED_AT_SUPPLY_WAREHOUSE, IN_TRANSIT,
    ACCEPTANCE_AT_STORAGE_WAREHOUSE; также допустимы: REPORTS_CONFIRMATION_AWAITING, REPORT_REJECTED,
    COMPLETED, REJECTED_AT_SUPPLY_WAREHOUSE, CANCELLED, OVERDUE. sort_by: ORDER_CREATION,
    ORDER_STATE_UPDATED_AT, TIMESLOT_FROM_UTC, TIMESLOT_FROM_LOCAL; sort_dir ASC/DESC.
    Пагинация: last_id из ответа."""
    if not states:
        states = SUPPLY_ORDER_ACTIVE_STATES
    body: dict[str, Any] = {"filter": {"states": states}, "limit": max(1, min(limit, 100)),
                            "sort_by": sort_by, "sort_dir": sort_dir}
    if last_id:
        body["last_id"] = last_id
    return _fmt(await _call("/v3/supply-order/list", body))


@mcp.tool()
async def supply_order_details(supply_order_id: int) -> str:
    """Подробная информация о заявке на поставку (v1/supply-order/details). supply_order_id — число."""
    return _fmt(await _call("/v1/supply-order/details", {"order_id": int(supply_order_id)}))


@mcp.tool()
async def supply_order_bundle(bundle_ids: Union[int, str, list[str]], limit: int = 100,
                              last_id: str = "", query: str = "",
                              sort_field: Optional[str] = None, is_asc: bool = False) -> str:
    """Состав поставки или заявки на поставку (v1/supply-order/bundle): SKU, offer_id,
    названия и количества товаров внутри поставки.
    bundle_ids — bundle_id из ответа supply_order_details (UUID-строка; одно значение,
    строка с запятыми или список строк — элементы только строковые). limit 1–100.
    Пагинация: передавайте last_id (SKU последнего элемента страницы), пока has_next=true.
    supply_order_details сам товарный состав не возвращает — сначала details, затем bundle.
    sort_field: SKU/NAME/QUANTITY/TOTAL_VOLUME_IN_LITRES; is_asc=true — по возрастанию."""
    try:
        ids = _str_list(bundle_ids, "bundle_ids")
    except ValueError as e:
        return str(e)
    if not ids:
        return "bundle_ids: обязательный параметр — bundle_id (UUID) из ответа supply_order_details."
    if len(ids) > 100:
        return f"bundle_ids: максимум 100 значений за один вызов, получено {len(ids)}."
    sort_field = (sort_field or "").strip().upper() or None
    if sort_field and sort_field not in ("SKU", "NAME", "QUANTITY", "TOTAL_VOLUME_IN_LITRES"):
        return "sort_field: допустимые значения SKU/NAME/QUANTITY/TOTAL_VOLUME_IN_LITRES."
    body: dict[str, Any] = {"bundle_ids": ids, "limit": max(1, min(limit, 100)), "is_asc": is_asc}
    if last_id:
        body["last_id"] = str(last_id)
    if query:
        body["query"] = query
    if sort_field:
        body["sort_field"] = sort_field
    return _fmt(await _call("/v1/supply-order/bundle", body))


@mcp.tool()
async def supply_draft_create(macrolocal_cluster_id: int, items: list[dict],
                              deletion_sku_mode: str = "FULL", supply_type: str = "DIRECT",
                              seller_warehouse_id: int = 0, dropoff_warehouse_id: int = 0,
                              dropoff_warehouse_type: str = "CROSS_DOCK",
                              delivery_type: str = "DROPOFF") -> str:
    """[ИЗМЕНЯЕТ ДАННЫЕ] Создать черновик заявки на поставку (v1/draft/direct/create для DIRECT,
    v1/draft/crossdock/create для CROSSDOCK).
    macrolocal_cluster_id — из cluster_list (поле macrolocal_cluster_id у кластера).
    items: [{"sku": int, "quantity": int}]. deletion_sku_mode: FULL или PARTIAL.
    Для CROSSDOCK заполните seller_warehouse_id (ваш склад) и dropoff_warehouse_id (склад Ozon);
    dropoff_warehouse_type: DELIVERY_POINT, SORTING_CENTER, CROSS_DOCK, ORDERS_RECEIVING_POINT, FULL_FILLMENT;
    delivery_type: DROPOFF или PICKUP. Возвращает draft_id — используйте его в supply_draft_info."""
    cluster_info = {"items": [{"sku": int(i.get("sku", 0)), "quantity": int(i.get("quantity", 1))} for i in items],
                    "macrolocal_cluster_id": int(macrolocal_cluster_id)}
    body: dict[str, Any] = {"cluster_info": cluster_info, "deletion_sku_mode": deletion_sku_mode}
    if supply_type == "CROSSDOCK":
        body["delivery_info"] = {
            "drop_off_warehouse": {"warehouse_id": int(dropoff_warehouse_id),
                                   "warehouse_type": dropoff_warehouse_type},
            "seller_warehouse_id": int(seller_warehouse_id),
            "type": delivery_type}
        path = "/v1/draft/crossdock/create"
    else:
        path = "/v1/draft/direct/create"
    return _fmt(await _call(path, body))


@mcp.tool()
async def supply_draft_info(draft_id: int) -> str:
    """Информация о черновике заявки на поставку (v2/draft/create/info). draft_id — число."""
    return _fmt(await _call("/v2/draft/create/info", {"draft_id": int(draft_id)}))


# -------------------- акции и промо --------------------

@mcp.tool()
async def actions_list() -> str:
    """Список акций Ozon (v1/actions, GET)."""
    return _fmt(await _call("/v1/actions", method="GET"))


@mcp.tool()
async def seller_actions_list(limit: int = 100) -> str:
    """Список акций, созданных продавцом (v1/seller-actions/list). Пагинация: offset."""
    return _fmt(await _call("/v1/seller-actions/list",
                            {"limit": max(1, min(limit, 1000)), "offset": 0}))


# -------------------- заявки покупателей на скидку --------------------

DISCOUNT_TASK_STATUSES = ("ALL", "NEW", "APPROVED", "DECLINED")
DISCOUNT_TASK_LIMITS = (5, 10, 15, 20, 30, 50)


@mcp.tool()
async def discounts_task_list(status: str = "ALL", limit: int = 50, last_id: int = 0) -> str:
    """Заявки покупателей на скидку (v2/actions/discounts-task/list). Read-only.
    status: ALL/NEW/APPROVED/DECLINED (по умолчанию ALL). limit — только 5/10/15/20/30/50.
    Пагинация: повторяйте вызовы, передавая last_id (id последней заявки из ответа),
    пока заявки не закончатся.
    ВАЖНО: поля email/first_name/last_name/patronymic — это сотрудник продавца,
    ОБРАБОТАВШИЙ заявку (одобривший/отклонивший/предложивший цену), а НЕ покупатель.
    Покупатель в ответе анонимен."""
    status = (status or "ALL").upper()
    if status not in DISCOUNT_TASK_STATUSES:
        return f"status должен быть одним из {', '.join(DISCOUNT_TASK_STATUSES)}, получено: {status!r}"
    if limit not in DISCOUNT_TASK_LIMITS:
        nearest = min(DISCOUNT_TASK_LIMITS, key=lambda x: abs(x - limit))
        return (f"limit должен быть одним из {', '.join(map(str, DISCOUNT_TASK_LIMITS))} "
                f"(Ozon не принимает другие значения; ближайшее к {limit} — {nearest}).")
    body: dict[str, Any] = {"status": status, "limit": limit}
    if last_id:
        body["last_id"] = int(last_id)
    return _fmt(await _call("/v2/actions/discounts-task/list", body))


# -------------------- чаты, категории --------------------

@mcp.tool()
async def chats_list(limit: int = 50, cursor: str = "") -> str:
    """Список чатов с покупателями (v3/chat/list). Пагинация: передавайте cursor из ответа."""
    body: dict[str, Any] = {"limit": max(1, min(limit, 100)), "filter": {"chat_status": "ALL"}}
    if cursor:
        body["cursor"] = cursor
    return _fmt(await _call("/v3/chat/list", body))


@mcp.tool()
async def chat_history(chat_id: str, limit: int = 50, from_message_id: int = 0) -> str:
    """История чата (v3/chat/history). Пагинация: передавайте from_message_id из ответа."""
    body: dict[str, Any] = {"chat_id": chat_id, "limit": max(1, min(limit, 1000))}
    if from_message_id:
        body["from_message_id"] = from_message_id
    return _fmt(await _call("/v3/chat/history", body))


@mcp.tool()
async def category_tree(language: str = "RU", category_id: int = 0) -> str:
    """Дерево категорий и типов товаров (v1/description-category/tree). language: RU, DEFAULT и др.
    Полное дерево ~1,3 МБ и обрезается лимитом ответа. Чтобы получить ветку целиком,
    вызовите повторно с category_id (description_category_id) из первого ответа."""
    data = await _call("/v1/description-category/tree", {"language": language})

    def find(node: dict) -> dict | None:
        if node.get("description_category_id") == category_id:
            return node
        for ch in node.get("children") or []:
            found = find(ch)
            if found is not None:
                return found
        return None

    if category_id:
        for root in data.get("result", []):
            found = find(root)
            if found is not None:
                return _fmt({"result": [found]})
        return _fmt({"result": [], "note": f"категория {category_id} не найдена в дереве (language={language})"})
    return _fmt(data)


@mcp.tool()
async def category_attributes(category_id: int, type_id: int) -> str:
    """Список характеристик категории для создания товара (v1/description-category/attribute).
    category_id — description_category_id и type_id — целые числа из category_tree."""
    return _fmt(await _call("/v1/description-category/attribute",
                            {"description_category_id": category_id, "type_id": type_id, "language": "RU"}))


# -------------------- универсальный вызов --------------------

@mcp.tool()
async def ozon_api_call(path: str, payload: Optional[dict] = None, method: str = "POST") -> str:
    """Универсальный вызов любого метода Ozon Seller API из справочника endpoints.json.
    КРАЙНЕЕ СРЕДСТВО: сначала ищите подходящий специализированный инструмент этого сервера
    (или find_endpoint по названию метода) — ozon_api_call используйте, только если
    подходящего тула нет.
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
    data = await _call(path, payload if method.upper() != "GET" else None, method=method)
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
