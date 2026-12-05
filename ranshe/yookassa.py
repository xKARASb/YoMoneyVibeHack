"""Deposit payment through the YooKassa MCP server.

This client uses create_payment and get_payment for deposits in a shop
configured to accept payments without receipts. create_payment returns pending and a
confirmation URL; that is not a captured payment. A later read uses
get_payment. The visit moves only when that read says succeeded.
The token is YOOKASSA_MCP_TOKEN. The shop is YOOKASSA_SHOP_ID.
Neither value is written into the source.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlparse

from ranshe.errors import PrecheckError
from ranshe.money import deposit_amount, money_string, rate_label

HACKATHON_URL = "https://mcp.yookassa.ru/hackathon"
_LINK_STATUSES = {"pending", "waiting_for_capture"}
_READ_STATUSES = _LINK_STATUSES | {"succeeded", "canceled"}


@dataclass(frozen=True)
class Payment:
    amount: Decimal
    currency: str
    url: str
    mode: str
    payment_id: str | None
    status: str
    mcp_calls: tuple[str, ...]
    shop_id: str | None = None


def dry_run_link(business_id: str) -> str:
    return f"https://dry-run.invalid/ranshe/FAKE-NOT-A-CHARGE/{business_id}"


class DryRunPayments:
    """No token: return the amount and a fake confirmation URL. Do not create a charge."""

    mode = "dry-run"

    def create_payment(
        self,
        *,
        business_id: str,
        service_name: str,
        price: Decimal,
        rate: Decimal,
        amount: Decimal,
    ) -> Payment:
        expected = deposit_amount(price, rate)
        if amount != expected:
            raise PrecheckError("Сухой прогон отказался создать платёж на сумму, отличную от аванса бизнеса.")
        return Payment(
            amount=expected,
            currency="RUB",
            url=dry_run_link(business_id),
            mode=self.mode,
            payment_id=None,
            status="dry-run",
            mcp_calls=(),
        )

    def get_payment(self, payment_id: str) -> Payment:
        raise PrecheckError(
            "В сухом прогоне get_payment не ходит в ЮKassa и не подтверждает оплату."
        )


class YooKassaMcpPayments:
    def __init__(
        self,
        token: str,
        url: str = "https://mcp.yookassa.ru",
        gateway_id: str = "",
        transport=None,
        shop_id: str = "",
    ):
        if not token:
            raise PrecheckError("Пустой токен MCP.")
        if not url.startswith("https://"):
            raise PrecheckError("Адрес MCP ЮKassa должен быть https.")
        self.mode = "yookassa-mcp"
        self._token = token
        self._url = url
        self._gateway_id = gateway_id
        self._shop_id = shop_id
        self._transport = transport
        self._protocol = "2025-03-26"
        self._session_id: str | None = None
        self._rpc_id = 0
        self._ready = False

    def __repr__(self) -> str:
        return f"YooKassaMcpPayments(url={self._url!r})"

    def create_payment(
        self,
        *,
        business_id: str,
        service_name: str,
        price: Decimal,
        rate: Decimal,
        amount: Decimal,
    ) -> Payment:
        expected = deposit_amount(price, rate)
        if amount != expected:
            raise PrecheckError("Сумма платежа должна совпадать с авансом бизнеса.")
        self._ensure_ready()
        tools = self._list_tools()
        if "create_payment" not in tools or "get_payment" not in tools:
            raise PrecheckError(
                "MCP-токен задан, но create_payment или get_payment недоступны. "
                "Платёж не создан, сообщение не отправлено."
            )
        description = _description(service_name, price, rate)
        arguments: dict = {
            "amount": {"value": money_string(expected), "currency": "RUB"},
            "description": description,
        }
        if self._gateway_id:
            arguments["gateway_id"] = self._gateway_id
        created = _unwrap(self._call("create_payment", arguments))
        try:
            self._check_for_link(created, expected)
        except PrecheckError as error:
            payment_id = created.get("id")
            suffix = f" Платёж {payment_id} не передаётся." if payment_id else ""
            raise PrecheckError(f"{error}{suffix} Сообщение не отправлено.") from error
        payment_id = str(created["id"])
        try:
            fetched = _unwrap(self._call("get_payment", {"id": payment_id}))
            fetched_amount = _amount(fetched)
        except PrecheckError as error:
            raise PrecheckError(
                f"Платёж {payment_id} не прошёл сверку. Ссылка не передаётся и сообщение не отправляется. "
                f"{error}"
            ) from error
        if str(fetched.get("id")) != payment_id:
            raise PrecheckError(
                f"get_payment вернул другой платёж, не {payment_id}. Сообщение не отправлено."
            )
        if fetched.get("status") not in _LINK_STATUSES:
            raise PrecheckError("При сверке ЮKassa вернула платёж, который уже нельзя оплатить.")
        for payload in (created, fetched):
            if self._shop_id and _shop_id(payload) not in (None, self._shop_id):
                raise PrecheckError("ЮKassa вернула платёж другого магазина.")
            if self._url == HACKATHON_URL and payload.get("test") is False:
                raise PrecheckError("ЮKassa вернула боевой платёж для тестового магазина.")
        if fetched_amount != expected:
            raise PrecheckError(
                f"Сумма при сверке {money_string(fetched_amount)} RUB не равна предоплате "
                f"{money_string(expected)} RUB. Ссылка не передаётся."
            )
        fetched_url = fetched.get("confirmation_url")
        if fetched_url and fetched_url != created["confirmation_url"]:
            raise PrecheckError(
                f"Ссылка платежа {payment_id} при сверке не совпала. Сообщение не отправлено."
            )
        url = _https_confirmation_url(str(created["confirmation_url"]))
        status = str(created.get("status") or "")
        if status not in _LINK_STATUSES:
            raise PrecheckError(
                f"Платёж {payment_id} в статусе {status}. Ссылку отправляем только для pending. Слот не занят."
            )
        return Payment(
            amount=expected,
            currency="RUB",
            url=url,
            mode=self.mode,
            payment_id=payment_id,
            status=status,
            mcp_calls=("create_payment", "get_payment"),
            shop_id=_shop_id(fetched) or _shop_id(created),
        )

    def get_payment(self, payment_id: str) -> Payment:
        if not payment_id:
            raise PrecheckError("Нет id платежа для get_payment.")
        self._ensure_ready()
        fetched = _unwrap(self._call("get_payment", {"id": payment_id}))
        if str(fetched.get("id")) != payment_id:
            raise PrecheckError(f"get_payment вернул другой платёж, не {payment_id}.")
        amount, currency = _money(fetched)
        status = str(fetched.get("status") or "")
        if status not in _READ_STATUSES:
            raise PrecheckError(f"Неизвестный статус платежа: {status}.")
        url = str(fetched.get("confirmation_url") or "")
        return Payment(
            amount=amount,
            currency=currency,
            url=url,
            mode=self.mode,
            payment_id=payment_id,
            status=status,
            mcp_calls=("get_payment",),
            shop_id=_shop_id(fetched),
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
        raise PrecheckError("MCP tools/list не закончился. Платёж не создан.")

    def _call(self, name: str, arguments: dict) -> dict:
        if name not in {"create_payment", "get_payment"}:
            raise PrecheckError(f"Инструмент {name} в этом срезе не вызывается.")
        return self._rpc("tools/call", {"name": name, "arguments": arguments})

    def _check_for_link(self, payload: dict, expected: Decimal) -> None:
        value = _amount(payload)
        if value != expected:
            raise PrecheckError(
                f"Сумма платежа {money_string(value)} {_currency(payload)} не равна предоплате "
                f"{money_string(expected)} RUB."
            )
        status = payload.get("status")
        if status not in _LINK_STATUSES:
            raise PrecheckError(f"Платёж в статусе {status}. Ссылка не отправляется.")
        _https_confirmation_url(str(payload.get("confirmation_url") or ""))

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
            summary = _error_summary(detail)
            raise PrecheckError(f"MCP ЮKassa вернул HTTP {result.status}: {summary[:300]}")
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


def build_payments(env: Mapping[str, str]):
    token = (env.get("YOOKASSA_MCP_TOKEN") or "").strip()
    if not token:
        return DryRunPayments()
    url = (env.get("YOOKASSA_MCP_URL") or "https://mcp.yookassa.ru").strip()
    gateway = (env.get("YOOKASSA_GATEWAY_ID") or "").strip()
    return YooKassaMcpPayments(token=token, url=url, gateway_id=gateway,
                              shop_id=(env.get("YOOKASSA_SHOP_ID") or "").strip())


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
        code = message.get("code") or "error"
        description = message.get("description") or "ошибка MCP"
        raise PrecheckError(f"MCP: {code} / {description}")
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
    if isinstance(structured, dict) and ("amount" in structured or "confirmation_url" in structured):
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
            raise PrecheckError("Ответ MCP не содержит JSON платежа.")
        value = json.loads(text[start : end + 1])
    if not isinstance(value, dict):
        raise PrecheckError("JSON платежа должен быть объектом.")
    return value


def _money(payload: dict) -> tuple[Decimal, str]:
    amount_raw = payload.get("amount") or {}
    try:
        value = Decimal(str(amount_raw["value"])).quantize(Decimal("0.01"))
        currency = str(amount_raw["currency"])
    except (KeyError, TypeError, ArithmeticError) as error:
        raise PrecheckError("Ответ MCP без суммы платежа.") from error
    return value, currency


def _amount(payload: dict) -> Decimal:
    value, currency = _money(payload)
    if currency != "RUB":
        raise PrecheckError(f"Валюта платежа {currency}, ожидается RUB.")
    return value


def _shop_id(payload: dict) -> str | None:
    raw = payload.get("shop_id")
    if raw is not None and str(raw).strip():
        return str(raw).strip()
    recipient = payload.get("recipient")
    if isinstance(recipient, dict) and recipient.get("account_id") is not None:
        account = str(recipient["account_id"]).strip()
        if account:
            return account
    return None


def _error_summary(body: str) -> str:
    try:
        message = json.loads(body)
    except json.JSONDecodeError:
        return body
    if not isinstance(message, dict):
        return body
    code = str(message.get("code") or "")
    description = str(message.get("description") or message.get("message") or "")
    if code or description:
        return f"{code} / {description}".strip(" /")
    return body


def _currency(payload: dict) -> str:
    amount_raw = payload.get("amount") or {}
    return str(amount_raw.get("currency") or "")


def _https_confirmation_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username
        or host in {"dry-run.invalid", "pay-link.invalid"}
    ):
        raise PrecheckError("Ссылка на оплату должна быть https и не учебной.")
    return url


def _description(service_name: str, price: Decimal, rate: Decimal) -> str:
    text = f"Предоплата {rate_label(rate)} от {money_string(price)} RUB: {service_name}"
    if len(text) > 128:
        raise PrecheckError("Описание платежа длиннее 128 символов.")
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
