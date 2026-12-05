"""Invoice for exactly 5% of the service price through the YooKassa MCP server.

The pay link is not opened. Opening the invoice page is what creates the payment.
The amount is checked with get_invoice before the link is returned.
This slice only issues an invoice.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlparse

from ranshe.clock import iso_utc, parse_utc
from ranshe.errors import PrecheckError
from ranshe.money import deposit_amount, money_string, rate_label


@dataclass(frozen=True)
class Invoice:
    amount: Decimal
    currency: str
    url: str
    mode: str
    invoice_id: str | None
    expires_at: datetime
    mcp_calls: tuple[str, ...]


def dry_run_link(business_id: str) -> str:
    return f"https://dry-run.invalid/ranshe/FAKE-NOT-A-CHARGE/{business_id}"


class DryRunInvoicer:
    """No token: print the amount and a fake link. Do not create a charge."""

    mode = "dry-run"

    def create_deposit(
        self,
        *,
        business_id: str,
        service_name: str,
        price: Decimal,
        rate: Decimal,
        amount: Decimal,
        expires_at,
    ) -> Invoice:
        expected = deposit_amount(price, rate)
        if amount != expected:
            raise PrecheckError("Сухой прогон отказался выставить сумму, отличную от аванса бизнеса.")
        return Invoice(
            amount=expected,
            currency="RUB",
            url=dry_run_link(business_id),
            mode=self.mode,
            invoice_id=None,
            expires_at=expires_at,
            mcp_calls=(),
        )


class YooKassaMcpInvoicer:
    def __init__(
        self,
        token: str,
        url: str = "https://mcp.yookassa.ru",
        gateway_id: str = "",
        transport=None,
    ):
        if not token:
            raise PrecheckError("Пустой токен MCP.")
        if not url.startswith("https://"):
            raise PrecheckError("Адрес MCP ЮKassa должен быть https.")
        self.mode = "yookassa-mcp"
        self._token = token
        self._url = url
        self._gateway_id = gateway_id
        self._transport = transport
        self._protocol = "2025-03-26"
        self._session_id: str | None = None
        self._rpc_id = 0
        self._ready = False

    def __repr__(self) -> str:
        return f"YooKassaMcpInvoicer(url={self._url!r})"

    def create_deposit(
        self,
        *,
        business_id: str,
        service_name: str,
        price: Decimal,
        rate: Decimal,
        amount: Decimal,
        expires_at,
    ) -> Invoice:
        expected = deposit_amount(price, rate)
        if amount != expected:
            raise PrecheckError("Сумма счёта должна совпадать с авансом бизнеса.")
        self._ensure_ready()
        tools = self._list_tools()
        if "create_invoice" not in tools or "get_invoice" not in tools:
            raise PrecheckError(
                "MCP-токен задан, но create_invoice или get_invoice недоступны. "
                "В тестовом магазине ЮKassa счетов нет. "
                "Счёт не создан, сообщение не отправлено."
            )
        expires = iso_utc(expires_at)
        description = _description(service_name, price, rate)
        arguments = {
            "amount": {"value": money_string(expected), "currency": "RUB"},
            "expires_at": expires,
            "description": description,
            "cart": [
                {
                    "description": description,
                    "price": {"value": money_string(expected), "currency": "RUB"},
                    "quantity": 1,
                }
            ],
        }
        created = _unwrap(self._call("create_invoice", arguments))
        try:
            self._check_invoice(created, expected, expires_at, require_url=True)
        except PrecheckError as error:
            invoice_id = created.get("id")
            suffix = f" Счёт {invoice_id} не передаётся." if invoice_id else ""
            raise PrecheckError(f"{error}{suffix} Сообщение не отправлено.") from error
        invoice_id = str(created["id"])
        try:
            fetched = _unwrap(self._call("get_invoice", {"id": invoice_id}))
            self._check_invoice(fetched, expected, expires_at, require_url=False)
        except PrecheckError as error:
            raise PrecheckError(
                f"Счёт {invoice_id} не прошёл сверку. Ссылка не передаётся и сообщение не отправляется. "
                f"{error}"
            ) from error
        if str(fetched.get("id")) != invoice_id:
            raise PrecheckError(
                f"get_invoice вернул другой счёт, не {invoice_id}. Сообщение не отправлено."
            )
        fetched_url = fetched.get("url")
        if fetched_url and fetched_url != created["url"]:
            raise PrecheckError(
                f"Ссылка счёта {invoice_id} при сверке не совпала. Сообщение не отправлено."
            )
        url = _https_invoice_url(str(created["url"]))
        return Invoice(
            amount=expected,
            currency="RUB",
            url=url,
            mode=self.mode,
            invoice_id=invoice_id,
            expires_at=expires_at,
            mcp_calls=("create_invoice", "get_invoice"),
        )

    def _ensure_ready(self) -> None:
        if self._ready:
            return
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "ranshe", "version": "0.1.0"},
            },
        )
        negotiated = result.get("protocolVersion")
        if isinstance(negotiated, str) and negotiated:
            self._protocol = negotiated
        self._rpc("notifications/initialized", None, notification=True)
        self._ready = True

    def _list_tools(self) -> set[str]:
        names: set[str] = set()
        cursor = None
        for _ in range(5):
            params: dict = {}
            if cursor:
                params["cursor"] = cursor
            result = self._rpc("tools/list", params)
            for tool in result.get("tools") or []:
                if isinstance(tool, dict) and tool.get("name"):
                    names.add(str(tool["name"]))
            cursor = result.get("nextCursor")
            if not cursor:
                return names
        raise PrecheckError("MCP tools/list не закончился. Счёт не создан.")

    def _call(self, name: str, arguments: dict) -> dict:
        if name not in {"create_invoice", "get_invoice"}:
            raise PrecheckError(f"Инструмент {name} в этом срезе не вызывается.")
        return self._rpc("tools/call", {"name": name, "arguments": arguments})

    def _check_invoice(
        self,
        payload: dict,
        expected: Decimal,
        slot: datetime,
        *,
        require_url: bool,
    ) -> None:
        amount_raw = payload.get("amount") or {}
        try:
            value = Decimal(str(amount_raw["value"])).quantize(Decimal("0.01"))
            currency = str(amount_raw["currency"])
        except (KeyError, TypeError, ArithmeticError) as error:
            raise PrecheckError("Ответ MCP без суммы счёта.") from error
        if value != expected or currency != "RUB":
            raise PrecheckError(
                f"Сумма на счёте {value} {currency} не равна предоплате "
                f"{money_string(expected)} RUB."
            )
        status = payload.get("status")
        if status != "pending":
            raise PrecheckError(f"Счёт в статусе {status}. Ссылка не отправляется.")
        if require_url:
            _https_invoice_url(str(payload.get("url") or ""))
        expires_at = payload.get("expires_at")
        if not expires_at:
            raise PrecheckError("В ответе нет срока счёта. Ссылка не отправляется.")
        actual = parse_utc(str(expires_at))
        delta = abs((actual - slot.astimezone(timezone.utc)).total_seconds())
        if delta > 90:
            raise PrecheckError(
                f"Срок счёта {expires_at} не совпадает со слотом. Ссылка не отправляется."
            )
        now = datetime.now(timezone.utc)
        if actual <= now:
            raise PrecheckError("Срок счёта уже прошёл. Ссылка не отправляется.")
        if actual - now > timedelta(days=30):
            raise PrecheckError("Срок счёта больше 30 дней. Ссылка не отправляется.")

    def _rpc(self, method: str, params: dict | None, *, notification: bool = False) -> dict:
        self._rpc_id += 1
        payload: dict = {"jsonrpc": "2.0", "method": method}
        expected_id = None
        if notification:
            if params is not None:
                payload["params"] = params
        else:
            expected_id = self._rpc_id
            payload["id"] = expected_id
            payload["params"] = {} if params is None else params
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        result = self._post(self._url, self._headers(), body, 30)
        if self._session_id is None:
            session = _header(result.headers, "Mcp-Session-Id")
            if session:
                self._session_id = session
        if notification:
            if result.status not in (200, 202, 204):
                detail = _redact(result.body.decode("utf-8", "replace"), self._token)
                raise PrecheckError(f"MCP не принял уведомление: HTTP {result.status}: {detail[:300]}")
            return {}
        if result.status >= 400:
            detail = _redact(result.body.decode("utf-8", "replace"), self._token)
            raise PrecheckError(f"MCP ЮKassa вернул HTTP {result.status}: {detail[:300]}")
        if not result.body:
            raise PrecheckError("Пустой ответ MCP ЮKassa.")
        content_type = _header(result.headers, "Content-Type") or ""
        message = parse_mcp_body(result.body, content_type)
        if str(message.get("id")) != str(expected_id):
            raise PrecheckError("MCP вернул ответ с другим id.")
        if "error" in message:
            err = message["error"]
            text = err.get("message") if isinstance(err, dict) else str(err)
            raise PrecheckError(f"MCP: {_redact(str(text), self._token)}")
        if not isinstance(message.get("result"), dict):
            raise PrecheckError("MCP вернул ответ без result.")
        return message["result"]

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": self._protocol,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        if self._gateway_id:
            headers["Mcp-Param-Gateway-Id"] = self._gateway_id
        return headers

    def _post(self, url, headers, body, timeout):
        if self._transport is not None:
            return self._transport(url, headers, body, timeout)
        from ranshe import http

        return http.urllib_post(url, headers, body, timeout)


def build_invoicer(env: Mapping[str, str]):
    token = env.get("YOOKASSA_MCP_TOKEN", "").strip()
    if not token:
        return DryRunInvoicer()
    url = (env.get("YOOKASSA_MCP_URL") or "https://mcp.yookassa.ru").strip()
    gateway = env.get("YOOKASSA_GATEWAY_ID", "").strip()
    return YooKassaMcpInvoicer(token=token, url=url, gateway_id=gateway)


def parse_mcp_body(body: bytes, content_type: str) -> dict:
    text = body.decode("utf-8")
    if "text/event-stream" in content_type.lower():
        return _parse_sse(text)
    try:
        message = json.loads(text)
    except json.JSONDecodeError as error:
        raise PrecheckError("MCP вернул не JSON.") from error
    if not isinstance(message, dict):
        raise PrecheckError("MCP вернул не объект JSON.")
    if message.get("type") == "error" and "jsonrpc" not in message:
        description = message.get("description") or "ошибка MCP"
        raise PrecheckError(f"MCP: {description}")
    return message


def _parse_sse(text: str) -> dict:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    found: list[dict] = []
    for block in normalized.split("\n\n"):
        data_lines = []
        for line in block.split("\n"):
            if line.startswith("data:"):
                data_lines.append(line[5:].lstrip())
        if not data_lines:
            continue
        raw = "\n".join(data_lines).strip()
        if not raw or raw == "[DONE]":
            continue
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            found.append(parsed)
    for item in found:
        if "result" in item or "error" in item:
            return item
    raise PrecheckError("В потоке MCP нет ответа JSON-RPC.")


def _unwrap(result: dict) -> dict:
    if result.get("isError"):
        text = _tool_text(result) or "ошибка инструмента"
        raise PrecheckError(f"Инструмент MCP вернул ошибку: {text[:300]}")
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and "amount" in structured:
        return structured
    if "amount" in result and "id" in result:
        return result
    text = _tool_text(result)
    if not text:
        raise PrecheckError("Инструмент MCP вернул пустой результат.")
    return _json_object(text)


def _tool_text(result: dict) -> str:
    parts: list[str] = []
    for item in result.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "text":
            parts.append(str(item.get("text") or ""))
    return "\n".join(parts).strip()


def _json_object(text: str) -> dict:
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            raise PrecheckError("Ответ MCP не содержит JSON счёта.")
        value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise PrecheckError("JSON счёта должен быть объектом.")
    return value


def _https_invoice_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username
        or host in {"dry-run.invalid", "pay-link.invalid"}
    ):
        raise PrecheckError("Ссылка счёта должна быть https и не учебной.")
    return url


def _description(service_name: str, price: Decimal, rate: Decimal) -> str:
    text = (
        f"Предоплата {rate_label(rate)} от {money_string(price)} RUB: {service_name}"
    )
    if len(text) > 128:
        raise PrecheckError("Описание счёта длиннее 128 символов.")
    return text


def _header(headers: dict[str, str], name: str) -> str | None:
    folded = name.lower()
    for key, value in headers.items():
        if key.lower() == folded:
            return value
    return None


def _redact(text: str, secret: str) -> str:
    if secret and secret in text:
        return text.replace(secret, "[redacted]")
    return text
