"""YCLIENTS REST client.

Shapes follow the official reference https://developers.yclients.com/ru/
(OpenAPI 3.0.3, server https://api.yclients.ru), read on 5 December 2026.
Each method names the doc section. Switching the base URL, partner token,
user token, and company id is configuration: the same calls hit the real
API or the emulator.

Authorization is one header, as in «Авторизация запросов API»:
`Bearer <partner_token>` or `Bearer <partner_token>, User <user_token>`.
Every call sends `Accept: application/vnd.yclients.v2+json`.
"""

import json
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from ranshe.errors import PrecheckError
from ranshe.http import HttpResult

ACCEPT = "application/vnd.yclients.v2+json"
DEFAULT_BASE_URL = "https://api.yclients.ru"

# Sections cited by the methods below. The contract test walks this list.
OPERATIONS = (
    ("authenticate", "POST", "/api/v1/auth", "Авторизация", "Авторизовать пользователя"),
    ("get_company", "GET", "/api/v1/company/{id}/", "Компании", "Получить компанию"),
    ("list_services", "GET", "/api/v1/company/{company_id}/services", "Услуги", "Получить список услуг / конкретную услугу"),
    ("get_service", "GET", "/api/v1/company/{company_id}/services/{service_id}", "Услуги", "Получить список услуг / конкретную услугу"),
    ("list_staff", "GET", "/api/v1/company/{company_id}/staff", "Сотрудники", "Получить список сотрудников / конкретного сотрудника"),
    ("get_staff", "GET", "/api/v1/company/{company_id}/staff/{staff_id}", "Сотрудники", "Получить список сотрудников / конкретного сотрудника"),
    ("search_clients", "POST", "/api/v1/company/{company_id}/clients/search", "Клиенты", "Получить список клиентов"),
    ("get_client", "GET", "/api/v1/client/{company_id}/{id}", "Клиенты", "Получить клиента"),
    ("list_records", "GET", "/api/v1/records/{company_id}", "Записи", "Получить список записей"),
    ("get_record", "GET", "/api/v1/record/{company_id}/{record_id}", "Записи", "Получить запись"),
    ("create_record", "POST", "/api/v1/records/{company_id}", "Записи", "Создать новую запись"),
    ("update_record", "PUT", "/api/v1/record/{company_id}/{record_id}", "Записи", "Изменить запись"),
    ("delete_record", "DELETE", "/api/v1/record/{company_id}/{record_id}", "Записи", "Удалить запись"),
    ("book_dates", "GET", "/api/v1/book_dates/{company_id}", "Онлайн-запись", "Получить список дат доступных для бронирования"),
    ("book_times", "GET", "/api/v1/book_times/{company_id}/{staff_id}/{date}", "Онлайн-запись", "Получить список сеансов доступных для бронирования"),
    ("get_webhook_settings", "GET", "/api/v1/hooks_settings/{company_id}", "Настройки уведомлений о событиях", "hooks_settings_response"),
    ("set_webhook_settings", "POST", "/api/v1/hooks_settings/{company_id}", "Настройки уведомлений о событиях", "hooks_settings_response"),
)


@dataclass(frozen=True)
class CompanyMap:
    default_id: int | None
    by_business: dict[str, int]

    def for_business(self, business_id: str) -> int:
        if business_id in self.by_business:
            return self.by_business[business_id]
        if self.default_id is not None:
            return self.default_id
        raise PrecheckError(
            "Нет company_id для этого бизнеса. Задайте YCLIENTS_COMPANY_ID или YCLIENTS_COMPANIES."
        )


def company_map_from_env(env) -> CompanyMap:
    raw_default = str(env.get("YCLIENTS_COMPANY_ID") or "").strip()
    default_id = int(raw_default) if raw_default else None
    by_business: dict[str, int] = {}
    raw_pairs = str(env.get("YCLIENTS_COMPANIES") or "").strip()
    if raw_pairs:
        for part in raw_pairs.split(","):
            business, separator, company = part.strip().partition("=")
            if not separator or not business or not company:
                raise PrecheckError(
                    "YCLIENTS_COMPANIES — пары business=company_id через запятую."
                )
            by_business[business] = int(company)
    return CompanyMap(default_id, by_business)


def _configured(env) -> bool:
    keys = (
        "YCLIENTS_BASE_URL",
        "YCLIENTS_PARTNER_TOKEN",
        "YCLIENTS_USER_TOKEN",
        "YCLIENTS_COMPANY_ID",
        "YCLIENTS_COMPANIES",
    )
    return any(str(env.get(key) or "").strip() for key in keys)


class YClientsClient:
    """HTTP calls. Tokens stay in memory and are not written to logs here."""

    def __init__(
        self,
        *,
        base_url: str,
        partner_token: str,
        user_token: str = "",
        companies: CompanyMap | None = None,
        transport=None,
        timeout: float = 10,
    ):
        self.base_url = base_url.rstrip("/")
        self.partner_token = partner_token
        self.user_token = user_token
        self.companies = companies or CompanyMap(None, {})
        self._transport = transport
        self._timeout = timeout

    def company_id_for(self, business_id: str) -> int:
        return self.companies.for_business(business_id)

    def authenticate(self, login: str, password: str, *, two_factor: dict | None = None) -> dict:
        """Авторизация / «Авторизовать пользователя». POST /api/v1/auth.

        201 returns the user object with user_token. 200 is the 2FA challenge
        (`data.uuid`, `data.flow`) and does not replace the stored token.
        The partner token goes alone: `Bearer <partner_token>`.
        """

        body: dict = {"login": login, "password": password}
        if two_factor is not None:
            body["2fa"] = two_factor
        status, payload = self._call("POST", "/api/v1/auth", body=body, user=False)
        if status == 201:
            token = payload.get("user_token") if isinstance(payload, dict) else None
            if not isinstance(token, str) or not token:
                raise PrecheckError("YCLIENTS auth не вернул user_token.")
            self.user_token = token
        return payload

    def get_company(self, company_id: int) -> dict:
        """Компании / «Получить компанию». GET /api/v1/company/{id}/."""

        return self._data("GET", f"/api/v1/company/{int(company_id)}/")

    def list_services(self, company_id: int, *, staff_id: int | None = None, category_id: int | None = None) -> dict:
        """Услуги / «Получить список услуг / конкретную услугу».

        GET /api/v1/company/{company_id}/services. The live host routes this
        collection next to the documented /services/{service_id} path.
        """

        return self._data(
            "GET",
            f"/api/v1/company/{int(company_id)}/services",
            query=_pairs(staff_id=staff_id, category_id=category_id),
        )

    def get_service(self, company_id: int, service_id: int) -> dict:
        """Услуги / «Получить список услуг / конкретную услугу».

        GET /api/v1/company/{company_id}/services/{service_id}.
        """

        return self._data("GET", f"/api/v1/company/{int(company_id)}/services/{int(service_id)}")

    def list_staff(self, company_id: int) -> dict:
        """Сотрудники / «Получить список сотрудников / конкретного сотрудника».

        GET /api/v1/company/{company_id}/staff.
        """

        return self._data("GET", f"/api/v1/company/{int(company_id)}/staff")

    def get_staff(self, company_id: int, staff_id: int) -> dict:
        """Сотрудники / «Получить список сотрудников / конкретного сотрудника».

        GET /api/v1/company/{company_id}/staff/{staff_id}.
        """

        return self._data("GET", f"/api/v1/company/{int(company_id)}/staff/{int(staff_id)}")

    def search_clients(
        self,
        company_id: int,
        *,
        page: int = 1,
        page_size: int = 200,
        fields: list[str] | None = None,
        filters: list | None = None,
        order_by: str = "name",
        order_by_direction: str = "asc",
    ) -> dict:
        """Клиенты / «Получить список клиентов».

        POST /api/v1/company/{company_id}/clients/search.
        """

        body = {
            "page": page,
            "page_size": page_size,
            "fields": fields or ["id", "name", "phone", "email"],
            "order_by": order_by,
            "order_by_direction": order_by_direction,
            "operation": "AND",
            "filters": filters or [],
        }
        return self._data("POST", f"/api/v1/company/{int(company_id)}/clients/search", body=body)

    def get_client(self, company_id: int, client_id: int) -> dict:
        """Клиенты / «Получить клиента». GET /api/v1/client/{company_id}/{id}."""

        return self._data("GET", f"/api/v1/client/{int(company_id)}/{int(client_id)}")

    def list_records(self, company_id: int, **query) -> dict:
        """Записи / «Получить список записей». GET /api/v1/records/{company_id}.

        Query keys match the doc: page, count, staff_id, client_id,
        start_date, end_date, changed_after, changed_before, with_deleted.
        """

        return self._data("GET", f"/api/v1/records/{int(company_id)}", query=_pairs(**query))

    def get_record(self, company_id: int, record_id: int) -> dict:
        """Записи / «Получить запись». GET /api/v1/record/{company_id}/{record_id}."""

        return self._data("GET", f"/api/v1/record/{int(company_id)}/{int(record_id)}")

    def create_record(self, company_id: int, body: dict) -> dict:
        """Записи / «Создать новую запись». POST /api/v1/records/{company_id}.

        The documented body carries staff_id, services, client, datetime,
        seance_length, save_if_busy, and send_sms. 201 returns data as a list.
        """

        return self._data("POST", f"/api/v1/records/{int(company_id)}", body=body)

    def update_record(self, company_id: int, record_id: int, body: dict) -> dict:
        """Записи / «Изменить запись». PUT /api/v1/record/{company_id}/{record_id}."""

        return self._data("PUT", f"/api/v1/record/{int(company_id)}/{int(record_id)}", body=body)

    def delete_record(self, company_id: int, record_id: int) -> None:
        """Записи / «Удалить запись». DELETE /api/v1/record/{company_id}/{record_id}.

        The documented success status is 204 with an empty body.
        """

        self._call("DELETE", f"/api/v1/record/{int(company_id)}/{int(record_id)}")

    def book_dates(
        self,
        company_id: int,
        *,
        staff_id: int | None = None,
        service_ids: list[int] | None = None,
        date: str | None = None,
    ) -> dict:
        """Онлайн-запись / «Получить список дат доступных для бронирования».

        GET /api/v1/book_dates/{company_id}. Partner token only.
        service_ids are sent as service_ids[] the way the doc example shows.
        """

        return self._data(
            "GET",
            f"/api/v1/book_dates/{int(company_id)}",
            query=_service_query(staff_id=staff_id, service_ids=service_ids, date=date),
            user=False,
        )

    def book_times(
        self,
        company_id: int,
        staff_id: int,
        date: str,
        *,
        service_ids: list[int] | None = None,
    ) -> dict:
        """Онлайн-запись / «Получить список сеансов доступных для бронирования».

        GET /api/v1/book_times/{company_id}/{staff_id}/{date}. Partner token only.
        date is YYYY-MM-DD. Each session has time, seance_length, and datetime.
        """

        return self._data(
            "GET",
            f"/api/v1/book_times/{int(company_id)}/{int(staff_id)}/{date}",
            query=_service_query(service_ids=service_ids),
            user=False,
        )

    def get_webhook_settings(self, company_id: int) -> dict:
        """«Настройки уведомлений о событиях», schema hooks_settings_response.

        GET /api/v1/hooks_settings/{company_id}. data.urls, data.active, and
        the resource flags (record, client, …) are 0 or 1.
        """

        return self._data("GET", f"/api/v1/hooks_settings/{int(company_id)}")

    def set_webhook_settings(self, company_id: int, body: dict) -> dict:
        """«Настройки уведомлений о событиях», schema hooks_settings_response.

        POST /api/v1/hooks_settings/{company_id}. urls is a list of strings,
        active is 0 or 1.
        """

        return self._data("POST", f"/api/v1/hooks_settings/{int(company_id)}", body=body)

    def _data(self, method: str, path: str, *, query=None, body=None, user: bool = True) -> dict:
        _status, payload = self._call(method, path, query=query, body=body, user=user)
        if not isinstance(payload, dict):
            raise PrecheckError(f"YCLIENTS {method} {path} вернул не объект.")
        return payload

    def _call(self, method: str, path: str, *, query=None, body=None, user: bool = True):
        url = self.base_url + path
        if query:
            url = url + "?" + urlencode(query)
        raw = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {
            "Accept": ACCEPT,
            "Content-Type": "application/json",
            "Authorization": self._authorization(user=user),
        }
        result = self._send(method, url, headers, raw)
        if result.status == 204:
            return result.status, None
        try:
            payload = json.loads(result.body.decode("utf-8")) if result.body else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        if result.status < 200 or result.status >= 300:
            raise PrecheckError(
                f"YCLIENTS {method} {path} → HTTP {result.status}. {_public_message(payload)}"
            )
        if isinstance(payload, dict) and payload.get("success") is False:
            raise PrecheckError(f"YCLIENTS {method} {path}. {_public_message(payload)}")
        return result.status, payload

    def _authorization(self, *, user: bool) -> str:
        if not self.partner_token:
            raise PrecheckError("Не задан YCLIENTS_PARTNER_TOKEN.")
        header = f"Bearer {self.partner_token}"
        if user:
            if not self.user_token:
                raise PrecheckError("Не задан YCLIENTS_USER_TOKEN.")
            header = f"{header}, User {self.user_token}"
        return header

    def _send(self, method: str, url: str, headers: dict, body: bytes | None) -> HttpResult:
        if self._transport is not None:
            return self._transport(method, url, headers, body)
        request = Request(url, data=body, headers={"User-Agent": "ranshe/yclients", **headers}, method=method)
        try:
            with urlopen(request, timeout=self._timeout) as response:
                return HttpResult(response.status, {}, response.read())
        except HTTPError as error:
            return HttpResult(error.code, {}, error.read())
        except (URLError, TimeoutError) as error:
            raise PrecheckError("Сеть недоступна при обращении к YCLIENTS.") from error


def _pairs(**query) -> list[tuple[str, str]]:
    pairs = []
    for key, value in query.items():
        if value is None:
            continue
        pairs.append((key, str(value)))
    return pairs


def _service_query(*, staff_id: int | None = None, service_ids: list[int] | None = None, date: str | None = None):
    pairs: list[tuple[str, str]] = []
    if staff_id is not None:
        pairs.append(("staff_id", str(staff_id)))
    if date is not None:
        pairs.append(("date", date))
    for service_id in service_ids or []:
        pairs.append(("service_ids[]", str(service_id)))
    return pairs


def _public_message(payload) -> str:
    if isinstance(payload, dict):
        meta = payload.get("meta")
        if isinstance(meta, dict) and meta.get("message"):
            return str(meta["message"])[:300]
        if payload.get("message"):
            return str(payload["message"])[:300]
    return "Запрос не выполнен."
