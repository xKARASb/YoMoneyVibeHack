"""YCLIENTS emulator.

Same paths and response envelopes as https://developers.yclients.com/ru/
(server https://api.yclients.ru). SQLite is seeded with the clinic and the
barbershop from the synthetic fixture. Cancelling a record in the journal
sends the record webhook the app already accepts.

This is not a YCLIENTS account. The partner token, user token, and password
are local stand-ins. Leave them unset and the emulator uses the demo values
below. Point the app at this process with YCLIENTS_BASE_URL.

The process itself always serves the API and the journal at the root, so
YCLIENTS_BASE_URL stays http://127.0.0.1:8001. Behind nginx the journal is
mounted at a prefix (deploy uses /yclients/). Pass that prefix as
X-Forwarded-Prefix, as root_path, or as YCLIENTS_EMULATOR_ROOT_PATH. Page
links, the cancel form, the redirect, and the request-log poll then stay
under the prefix. The API paths the app calls are unchanged.
"""

import hmac
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.error import HTTPError, URLError
from urllib.request import Request as UrlRequest, urlopen

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from ranshe.clock import MOSCOW, moment_iso
from ranshe.facts import comment_of
from ranshe.schedule import default_fixture_path, load_businesses

DEMO_PARTNER = "emulator-partner"
DEMO_USER = "emulator-user"
DEMO_LOGIN = "demo@ranshe.invalid"
DEMO_PASSWORD = "demo-password"
COMPANY_IDS = {"clinic-svetlaya": 997441, "barbershop-ugol": 88001}
STAFF_IDS = {"clinic-svetlaya": 3094597, "barbershop-ugol": 77011}
SERVICE_IDS = {
    "svc-therapy": 25184394,
    "svc-uzd": 25184395,
    "svc-cut": 25185001,
    "svc-beard": 25185002,
}
RECORD_IDS = {"apt-clinic-freed": 1561921428, "apt-barber-freed": 42}
HOOK_FLAGS = (
    "salon",
    "service_category",
    "service",
    "good",
    "master",
    "client",
    "record",
    "goods_operations_sale",
    "goods_operations_receipt",
    "goods_operations_consumable",
    "goods_operations_stolen",
    "goods_operations_move",
    "finances_operation",
)
_ACCEPT = "application/vnd.yclients.v2+json"
_AUTH = re.compile(r"^Bearer\s+(\S+?)(?:,\s*User\s+(\S+))?$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY,
    business_id TEXT NOT NULL,
    title TEXT NOT NULL,
    city TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS staff (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    specialization TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS services (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    category_id INTEGER NOT NULL,
    price_min TEXT NOT NULL,
    duration INTEGER NOT NULL,
    api_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clients (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    phone TEXT NOT NULL,
    email TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    time_not_before TEXT NOT NULL DEFAULT '',
    time_not_after TEXT NOT NULL DEFAULT '',
    preference TEXT NOT NULL DEFAULT '',
    past_reply TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL,
    staff_id INTEGER NOT NULL,
    client_id INTEGER NOT NULL,
    service_id INTEGER NOT NULL,
    starts_at TEXT NOT NULL,
    seance_length INTEGER NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    api_id TEXT NOT NULL DEFAULT '',
    attendance INTEGER NOT NULL DEFAULT 0,
    prepaid INTEGER NOT NULL DEFAULT 0,
    deleted INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS hooks (
    company_id INTEGER PRIMARY KEY,
    settings TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    direction TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    status INTEGER,
    headers TEXT NOT NULL,
    body TEXT NOT NULL
);
"""


class ApiError(Exception):
    def __init__(self, status: int, body: dict):
        self.status = status
        self.body = body


def create_emulator(
    db_path: str,
    *,
    now: datetime | None = None,
    fixture_path=None,
    partner_token: str | None = None,
    user_token: str | None = None,
    login: str | None = None,
    password: str | None = None,
    webhook_url: str | None = None,
    deliver=None,
    env: dict | None = None,
) -> FastAPI:
    settings = env if env is not None else os.environ
    moment = now or datetime.now(MOSCOW)
    if moment.tzinfo is None:
        raise ValueError("Часы эмулятора без часового пояса.")
    partner = partner_token or str(settings.get("YCLIENTS_PARTNER_TOKEN") or "") or DEMO_PARTNER
    user = user_token or str(settings.get("YCLIENTS_USER_TOKEN") or "") or DEMO_USER
    user_login = login or str(settings.get("YCLIENTS_LOGIN") or "") or DEMO_LOGIN
    user_password = password or str(settings.get("YCLIENTS_PASSWORD") or "") or DEMO_PASSWORD
    if webhook_url is None:
        webhook_url = str(settings.get("YCLIENTS_EMULATOR_WEBHOOK") or "http://127.0.0.1:8000/yclients/webhook")
    root_prefix = _normalize_prefix(str(settings.get("YCLIENTS_EMULATOR_ROOT_PATH") or ""))
    businesses = load_businesses(fixture_path or default_fixture_path(), now=moment)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    _seed(conn, businesses, moment, webhook_url)
    app = FastAPI(title="YCLIENTS emulator", redirect_slashes=False)
    state = app.state
    state.conn = conn
    state.lock = threading.Lock()
    state.partner = partner
    state.user = user
    state.login = user_login
    state.password = user_password
    state.seed_day = moment.astimezone(MOSCOW).date().isoformat()
    state.deliver = deliver or _urllib_deliver
    state.inline_deliver = deliver is not None
    state.root_prefix = root_prefix

    @app.exception_handler(ApiError)
    async def api_error(_request: Request, exc: ApiError):
        return JSONResponse(status_code=exc.status, content=exc.body)

    @app.middleware("http")
    async def log_api(request: Request, call_next):
        path = request.url.path
        raw = b""
        if path.startswith("/api/"):
            raw = await request.body()
        response = await call_next(request)
        if path.startswith("/api/"):
            query = request.url.query
            shown = path if not query else f"{path}?{query}"
            _log(
                request.app,
                direction="in",
                method=request.method,
                path=shown,
                status=response.status_code,
                headers=_mask_headers(request.headers),
                body=_redact_body(raw),
            )
        return response

    @app.get("/", response_class=HTMLResponse)
    def journal(request: Request, company_id: int | None = None, date: str | None = None):
        prefix = _public_prefix(request, state.root_prefix)
        with state.lock:
            page = _page(conn, company_id, date, state.seed_day, prefix)
        return HTMLResponse(page)

    @app.get("/journal/feed")
    def feed(request: Request, company_id: int | None = None, date: str | None = None):
        prefix = _public_prefix(request, state.root_prefix)
        with state.lock:
            return _feed(conn, company_id, date, state.seed_day, prefix)

    @app.post("/journal/cancel/{company_id}/{record_id}")
    def journal_cancel(company_id: int, record_id: int, request: Request, date: str | None = None):
        _remove(app, company_id, record_id)
        day = date or state.seed_day
        prefix = _public_prefix(request, state.root_prefix)
        return RedirectResponse(f"{prefix}/?company_id={company_id}&date={day}", status_code=303)

    @app.post("/api/v1/auth")
    async def auth(request: Request):
        _guard(request, user=False)
        body = await _object(request)
        login_value = body.get("login")
        password_value = body.get("password")
        if not isinstance(login_value, str) or not login_value or not isinstance(password_value, str) or not password_value:
            _invalid("Нужны login и password.")
        if not hmac.compare_digest(login_value, state.login) or not hmac.compare_digest(password_value, state.password):
            _fail(401, "Неверный логин или пароль.")
        return JSONResponse(
            {
                "id": 1,
                "user_token": state.user,
                "name": "Демо Раньше",
                "phone": "79000000000",
                "login": state.login,
                "email": state.login,
                "avatar": "",
                "is_approved": True,
                "is_email_confirmed": True,
            },
            status_code=201,
        )

    @app.get("/api/v1/company/{company_id}")
    @app.get("/api/v1/company/{company_id}/")
    def company(company_id: int, request: Request):
        _guard(request, user=True)
        with state.lock:
            row = conn.execute("SELECT * FROM companies WHERE id = ?", (company_id,)).fetchone()
        if row is None:
            _fail(404, "Филиал не найден.")
        return _ok(
            {
                "id": row["id"],
                "title": row["title"],
                "country_id": 1,
                "country": "Россия",
                "city_id": 2,
                "city": row["city"],
                "timezone_name": "Europe/Moscow",
                "address": row["city"],
                "phone_confirmation": False,
                "active": 1,
                "business_type_id": 1,
            },
            meta={},
        )

    @app.get("/api/v1/company/{company_id}/services")
    def services(company_id: int, request: Request):
        _guard(request, user=True)
        return _ok(_service_rows(app, company_id, None), meta={"total_count": _service_count(app, company_id, None)})

    @app.get("/api/v1/company/{company_id}/services/{service_id}")
    def service(company_id: int, service_id: int, request: Request):
        _guard(request, user=True)
        rows = _service_rows(app, company_id, service_id)
        if service_id and not rows:
            _fail(404, "Услуга не найдена.")
        return _ok(rows, meta={"total_count": len(rows)})

    @app.get("/api/v1/company/{company_id}/staff")
    def staff_list(company_id: int, request: Request):
        _guard(request, user=True)
        rows = _staff_rows(app, company_id, None)
        return _ok(rows, meta={"total_count": len(rows)})

    @app.get("/api/v1/company/{company_id}/staff/{staff_id}")
    def staff_one(company_id: int, staff_id: int, request: Request):
        _guard(request, user=True)
        rows = _staff_rows(app, company_id, staff_id)
        if staff_id and not rows:
            _fail(404, "Сотрудник не найден.")
        return _ok(rows, meta={"total_count": len(rows)})

    @app.post("/api/v1/company/{company_id}/clients/search")
    async def clients_search(company_id: int, request: Request):
        _guard(request, user=True)
        body = await _object(request)
        _require_company(app, company_id)
        page = _positive(body.get("page", 1), "page")
        page_size = _positive(body.get("page_size", 25), "page_size")
        if page_size > 200:
            _invalid("page_size не больше 200.")
        with state.lock:
            rows = conn.execute(
                "SELECT * FROM clients WHERE company_id = ? ORDER BY name, id",
                (company_id,),
            ).fetchall()
        matched = [row for row in rows if _client_matches(row, body.get("filters") or [])]
        total = len(matched)
        start = (page - 1) * page_size
        data = [_client_body(row) for row in matched[start : start + page_size]]
        return _ok(data, meta={"page": page, "total_count": total})

    @app.get("/api/v1/client/{company_id}/{client_id}")
    def client_one(company_id: int, client_id: int, request: Request):
        _guard(request, user=True)
        with state.lock:
            row = conn.execute(
                "SELECT * FROM clients WHERE company_id = ? AND id = ?",
                (company_id, client_id),
            ).fetchone()
        if row is None:
            _fail(404, "Клиент не найден.")
        return _ok(_client_body(row))

    @app.get("/api/v1/records/{company_id}")
    def records(company_id: int, request: Request):
        _guard(request, user=True)
        _require_company(app, company_id)
        params = request.query_params
        page = _positive(params.get("page", "1"), "page")
        count = _positive(params.get("count", "25"), "count")
        if count > 300:
            _invalid("count не больше 300.")
        with state.lock:
            rows = _select_records(conn, company_id, params)
        total = len(rows)
        start = (page - 1) * count
        data = [_record_body(app, row) for row in rows[start : start + count]]
        return _ok(data, meta={"page": page, "total_count": total})

    @app.post("/api/v1/records/{company_id}")
    async def create_record(company_id: int, request: Request):
        _guard(request, user=True)
        body = await _object(request)
        _require_company(app, company_id)
        with state.lock:
            record_id = _insert_record(conn, company_id, body)
            row = conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
            payload = _record_body(app, row)
        _emit(app, company_id, "create", payload)
        return _ok([payload], meta=[], status=201)

    @app.get("/api/v1/record/{company_id}/{record_id}")
    def record_one(company_id: int, record_id: int, request: Request):
        _guard(request, user=True)
        with state.lock:
            row = conn.execute(
                "SELECT * FROM records WHERE company_id = ? AND id = ?",
                (company_id, record_id),
            ).fetchone()
        if row is None:
            _fail(404, "Запись не найдена.")
        return _ok(_record_body(app, row))

    @app.put("/api/v1/record/{company_id}/{record_id}")
    async def update_record(company_id: int, record_id: int, request: Request):
        _guard(request, user=True)
        body = await _object(request)
        if not body:
            _invalid("Пустое тело изменения записи.")
        with state.lock:
            row = _apply_update(conn, company_id, record_id, body)
            payload = _record_body(app, row)
        _emit(app, company_id, "update", payload)
        return _ok(payload, meta=[], status=201)

    @app.delete("/api/v1/record/{company_id}/{record_id}")
    def delete_record(company_id: int, record_id: int, request: Request):
        _guard(request, user=True)
        removed = _remove(app, company_id, record_id)
        if removed is None:
            _fail(404, "Запись не найдена.")
        return Response(status_code=204)

    @app.get("/api/v1/book_dates/{company_id}")
    def book_dates(company_id: int, request: Request):
        _guard(request, user=False, public=True)
        _require_company(app, company_id)
        staff_id = request.query_params.get("staff_id")
        service_ids = _query_ints(request, "service_ids")
        seance = _seance_for(app, company_id, service_ids)
        year, month = _month(request.query_params.get("date"), state.seed_day)
        days = []
        with state.lock:
            staff_ids = _staff_filter(conn, company_id, staff_id)
            for day in range(1, 32):
                try:
                    current = datetime(year, month, day, tzinfo=MOSCOW)
                except ValueError:
                    break
                if _free_starts(conn, company_id, staff_ids, current.date(), seance):
                    days.append(day)
        booking_days = {str(month): [str(day) for day in days]}
        stamps = [
            int(datetime(year, month, day, tzinfo=timezone.utc).timestamp()) for day in days
        ]
        return _ok(
            {
                "booking_days": booking_days,
                "booking_dates": stamps,
                "working_days": booking_days,
                "working_dates": stamps,
            }
        )

    @app.get("/api/v1/book_times/{company_id}/{staff_id}/{date}")
    def book_times(company_id: int, staff_id: int, date: str, request: Request):
        _guard(request, user=False, public=True)
        _require_company(app, company_id)
        try:
            day = datetime.strptime(date, "%Y-%m-%d").date()
        except ValueError:
            _invalid("date должен быть YYYY-MM-DD.")
        service_ids = _query_ints(request, "service_ids")
        seance = _seance_for(app, company_id, service_ids)
        with state.lock:
            if conn.execute(
                "SELECT id FROM staff WHERE company_id = ? AND id = ?",
                (company_id, staff_id),
            ).fetchone() is None:
                _fail(404, "Сотрудник не найден.")
            starts = _free_starts(conn, company_id, [staff_id], day, seance)
        data = [
            {
                "time": item.astimezone(MOSCOW).strftime("%H:%M"),
                "seance_length": seance,
                "datetime": int(item.timestamp()),
            }
            for item in starts
        ]
        return _ok(data)

    @app.get("/api/v1/hooks_settings/{company_id}")
    def hooks_get(company_id: int, request: Request):
        _guard(request, user=True)
        _require_company(app, company_id)
        with state.lock:
            settings_body = _hooks(conn, company_id)
        return _ok(settings_body)

    @app.post("/api/v1/hooks_settings/{company_id}")
    async def hooks_set(company_id: int, request: Request):
        _guard(request, user=True)
        body = await _object(request)
        _require_company(app, company_id)
        saved = _validate_hooks(body)
        with state.lock:
            conn.execute(
                "INSERT INTO hooks (company_id, settings) VALUES (?, ?) "
                "ON CONFLICT(company_id) DO UPDATE SET settings = excluded.settings",
                (company_id, json.dumps(saved, ensure_ascii=False)),
            )
            conn.commit()
        return _ok(saved)

    return app


def _seed(conn, businesses, moment: datetime, webhook_url: str) -> None:
    if conn.execute("SELECT COUNT(*) AS n FROM companies").fetchone()["n"]:
        return
    stamp = moment_iso(moment)
    sequence = 810000
    for business in businesses:
        company_id = COMPANY_IDS[business.id]
        staff_id, specialization = STAFF_IDS[business.id], _specialization(business.kind)
        conn.execute(
            "INSERT INTO companies (id, business_id, title, city) VALUES (?, ?, ?, ?)",
            (company_id, business.id, business.name, business.city),
        )
        conn.execute(
            "INSERT INTO staff (id, company_id, name, specialization) VALUES (?, ?, ?, ?)",
            (staff_id, company_id, business.freed.specialist, specialization),
        )
        known_services = {business.service.id: business.service}
        for visit in business.visits:
            known_services.setdefault(visit.service_id, None)
        for service_key, service in known_services.items():
            if service is None:
                title, price, duration = service_key, "1000.00", 1800
            else:
                title, price = service.name, format(service.price, "f")
                duration = int(service.duration_minutes) * 60
            conn.execute(
                """
                INSERT INTO services (id, company_id, title, category_id, price_min, duration, api_id)
                VALUES (?, ?, ?, 1, ?, ?, ?)
                """,
                (SERVICE_IDS[service_key], company_id, title, price, duration, service_key),
            )
        client_ids = {}
        origin = 15 if business.id == "clinic-svetlaya" else 80
        for index, person in enumerate(business.people):
            client_id = origin + index
            client_ids[person.id] = client_id
            facts = person.facts
            conn.execute(
                """
                INSERT INTO clients (
                    id, company_id, name, phone, email, comment,
                    time_not_before, time_not_after, preference, past_reply
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    client_id,
                    company_id,
                    person.name,
                    _digits(person.phone) or f"7900{client_id:07d}",
                    person.email or "",
                    comment_of(facts.time_not_before, facts.time_not_after, facts.preference),
                    facts.time_not_before or "",
                    facts.time_not_after or "",
                    facts.preference,
                    facts.past_reply,
                ),
            )
        primary = business.service.id
        _insert_seed_record(
            conn,
            record_id=RECORD_IDS[business.freed.appointment_id],
            company_id=company_id,
            staff_id=staff_id,
            client_id=client_ids[business.freed.cancelled_client_id],
            service_id=SERVICE_IDS[primary],
            starts_at=moment_iso(business.freed.starts_at),
            seance_length=int(business.service.duration_minutes) * 60,
            api_id=business.freed.appointment_id,
            stamp=stamp,
        )
        for visit in business.visits:
            sequence += 1
            record_id = RECORD_IDS.get(visit.id, sequence)
            service = known_services.get(visit.service_id) or business.service
            length = int(service.duration_minutes) * 60 if service is not None and visit.service_id == primary else 1800
            if visit.service_id == primary:
                length = int(business.service.duration_minutes) * 60
            _insert_seed_record(
                conn,
                record_id=record_id,
                company_id=company_id,
                staff_id=staff_id,
                client_id=client_ids[visit.client_id],
                service_id=SERVICE_IDS[visit.service_id],
                starts_at=moment_iso(visit.starts_at),
                seance_length=length,
                api_id=visit.id,
                prepaid=1 if visit.prepaid else 0,
                stamp=stamp,
            )
        flags = {name: 0 for name in HOOK_FLAGS}
        flags["record"] = 1 if webhook_url else 0
        conn.execute(
            "INSERT INTO hooks (company_id, settings) VALUES (?, ?)",
            (
                company_id,
                json.dumps(
                    {"urls": [webhook_url] if webhook_url else [], "active": 1 if webhook_url else 0, **flags},
                    ensure_ascii=False,
                ),
            ),
        )
    conn.commit()


def _insert_seed_record(conn, **fields) -> None:
    conn.execute(
        """
        INSERT INTO records (
            id, company_id, staff_id, client_id, service_id, starts_at, seance_length,
            api_id, prepaid, created_at, changed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            fields["record_id"],
            fields["company_id"],
            fields["staff_id"],
            fields["client_id"],
            fields["service_id"],
            fields["starts_at"],
            fields["seance_length"],
            fields["api_id"],
            int(fields.get("prepaid") or 0),
            fields["stamp"],
            fields["stamp"],
        ),
    )


def _specialization(kind: str) -> str:
    return "Терапевт" if kind == "clinic" else "Барбер"


def _digits(phone: str | None) -> str:
    if not phone:
        return ""
    return "".join(character for character in phone if character.isdigit())


def _guard(request: Request, *, user: bool, public: bool = False) -> None:
    accept = request.headers.get("accept", "")
    if accept and "*/*" not in accept and _ACCEPT not in accept:
        _fail(400, "Заголовок Accept должен быть application/vnd.yclients.v2+json.")
    header = request.headers.get("authorization", "")
    match = _AUTH.fullmatch(header.strip()) if header else None
    partner = match.group(1) if match else ""
    user_token = match.group(2) if match else None
    state = request.app.state
    if public:
        if not partner:
            raise ApiError(401, {"message": "Authorization token required"})
        if not hmac.compare_digest(partner, state.partner):
            raise ApiError(401, {"message": "Unknown token"})
        return
    if not header or not partner:
        _fail(401, "Не указаны авторизационные данные")
    if not hmac.compare_digest(partner, state.partner):
        _fail(401, "Не указан идентификатор партнера.")
    if user and (not user_token or not hmac.compare_digest(user_token, state.user)):
        _fail(401, "Не авторизован.")


def _fail(status: int, message: str) -> None:
    raise ApiError(status, {"success": False, "data": None, "meta": {"message": message}})


def _invalid(message: str) -> None:
    raise ApiError(
        422,
        {
            "success": False,
            "data": None,
            "meta": {"message": message, "errors": [{"message": message}]},
        },
    )


async def _object(request: Request) -> dict:
    content_type = request.headers.get("content-type", "")
    if "application/json" not in content_type:
        _invalid("Content-Type должен быть application/json.")
    try:
        body = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        _invalid("Тело должно быть JSON.")
    if not isinstance(body, dict):
        _invalid("Тело должно быть объектом JSON.")
    return body


def _ok(data, meta=None, status: int = 200):
    return JSONResponse({"success": True, "data": data, "meta": [] if meta is None else meta}, status_code=status)


def _positive(value, label: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        _invalid(f"{label} должен быть целым числом.")
    if number < 1:
        _invalid(f"{label} должен быть больше нуля.")
    return number


def _require_company(app: FastAPI, company_id: int) -> None:
    with app.state.lock:
        row = app.state.conn.execute("SELECT id FROM companies WHERE id = ?", (company_id,)).fetchone()
    if row is None:
        _fail(404, "Филиал не найден.")


def _service_rows(app: FastAPI, company_id: int, service_id: int | None):
    _require_company(app, company_id)
    sql = "SELECT * FROM services WHERE company_id = ?"
    args: list = [company_id]
    if service_id:
        sql += " AND id = ?"
        args.append(service_id)
    with app.state.lock:
        rows = app.state.conn.execute(sql, args).fetchall()
        staff = app.state.conn.execute(
            "SELECT id FROM staff WHERE company_id = ?",
            (company_id,),
        ).fetchall()
    return [_service_body(row, [item["id"] for item in staff]) for row in rows]


def _service_count(app, company_id, service_id):
    return len(_service_rows(app, company_id, service_id))


def _service_body(row, staff_ids: list[int]) -> dict:
    return {
        "id": row["id"],
        "title": row["title"],
        "category_id": row["category_id"],
        "price_min": row["price_min"],
        "price_max": row["price_min"],
        "discount": "0",
        "comment": "",
        "weight": "0",
        "active": "1",
        "api_id": row["api_id"],
        "staff": [{"id": staff_id, "seance_length": row["duration"]} for staff_id in staff_ids],
        "duration": row["duration"],
        "prepaid": "forbidden",
    }


def _staff_rows(app: FastAPI, company_id: int, staff_id: int | None):
    _require_company(app, company_id)
    sql = "SELECT * FROM staff WHERE company_id = ?"
    args: list = [company_id]
    if staff_id:
        sql += " AND id = ?"
        args.append(staff_id)
    with app.state.lock:
        rows = app.state.conn.execute(sql, args).fetchall()
    return [_staff_body(row) for row in rows]


def _staff_body(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "company_id": row["company_id"],
        "specialization": row["specialization"],
        "position": {"id": 1, "title": row["specialization"]},
        "avatar": "",
        "avatar_big": "",
        "fired": 0,
        "status": 0,
        "hidden": 0,
        "rating": 0,
        "prepaid": "forbidden",
        "weight": 0,
        "is_bookable": True,
        "schedule_till": "2026-12-31",
    }


def _client_matches(row, filters) -> bool:
    if not isinstance(filters, list):
        _invalid("filters должен быть массивом.")
    for item in filters:
        if not isinstance(item, dict):
            _invalid("Фильтр клиента должен быть объектом.")
        kind = item.get("type")
        state = item.get("state") or {}
        if kind == "quick_search":
            needle = str(state.get("value") or "").casefold()
            if needle and needle not in row["name"].casefold() and needle not in row["phone"]:
                return False
        elif kind == "id":
            values = state.get("value") or []
            if row["id"] not in values:
                return False
    return True


def _client_body(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "surname": "",
        "patronymic": "",
        "display_name": row["name"],
        "phone": row["phone"],
        "email": row["email"],
        "categories": [],
        "sex_id": 0,
        "sex": "Неизвестно",
        "discount": 0,
        "importance_id": 0,
        "importance": "Без класса важности",
        "card": "",
        "birth_date": "",
        "comment": row["comment"],
        "sms_check": 0,
        "sms_bot": 0,
        "sms_not": 0,
        "spent": 0,
        "paid": 0,
        "balance": 0,
        "visits": 0,
        "last_change_date": moment_iso(datetime.now(MOSCOW)),
        "custom_fields": _custom_fields(row),
    }


def _custom_fields(row) -> list[dict]:
    fields = []
    for code in ("time_not_before", "time_not_after", "preference", "past_reply"):
        value = row[code] if code in row.keys() else ""
        if isinstance(value, str) and value.strip():
            fields.append({"code": code, "title": code, "value": value.strip()})
    return fields


def _select_records(conn, company_id: int, params):
    sql = "SELECT * FROM records WHERE company_id = ?"
    args: list = [company_id]
    if params.get("with_deleted") not in {"1", "true", "True"}:
        sql += " AND deleted = 0"
    for key in ("staff_id", "client_id"):
        raw = params.get(key)
        if not raw:
            continue
        try:
            number = int(raw)
        except ValueError:
            _invalid(f"{key} должен быть числом.")
        sql += f" AND {key} = ?"
        args.append(number)
    sql += " ORDER BY starts_at, id"
    rows = conn.execute(sql, args).fetchall()
    start = params.get("start_date")
    end = params.get("end_date")

    def kept(row):
        day = row["starts_at"][:10]
        if start and day < start:
            return False
        if end and day > end:
            return False
        return True

    return [row for row in rows if kept(row)]


def _record_body(app: FastAPI, row) -> dict:
    conn = app.state.conn
    staff = conn.execute("SELECT * FROM staff WHERE id = ?", (row["staff_id"],)).fetchone()
    client = conn.execute("SELECT * FROM clients WHERE id = ?", (row["client_id"],)).fetchone()
    service = conn.execute("SELECT * FROM services WHERE id = ?", (row["service_id"],)).fetchone()
    cost = int(Decimal(service["price_min"]))
    starts = datetime.fromisoformat(row["starts_at"])
    attendance = row["attendance"]
    return {
        "id": row["id"],
        "company_id": row["company_id"],
        "staff_id": row["staff_id"],
        "services": [
            {
                "id": service["id"],
                "title": service["title"],
                "cost": cost,
                "cost_to_pay": cost,
                "manual_cost": cost,
                "cost_per_unit": cost,
                "discount": 0,
                "first_cost": cost,
                "amount": 1,
            }
        ],
        "goods_transactions": [],
        "staff": {
            "id": staff["id"],
            "name": staff["name"],
            "specialization": staff["specialization"],
            "position": {"id": 1, "title": staff["specialization"]},
            "avatar": "",
            "avatar_big": "",
            "rating": 0,
            "votes_count": 0,
        },
        "client": {
            "id": client["id"],
            "name": client["name"],
            "surname": "",
            "patronymic": "",
            "display_name": client["name"],
            "phone": client["phone"],
            "email": client["email"],
            "card": "",
            "success_visits_count": 0,
            "fail_visits_count": 0,
            "discount": 0,
            "comment": client["comment"],
            "custom_fields": _custom_fields(client),
        },
        "clients_count": 1,
        "date": starts.astimezone(MOSCOW).strftime("%Y-%m-%d %H:%M:%S"),
        "datetime": moment_iso(starts),
        "create_date": row["created_at"],
        "comment": row["comment"],
        "online": False,
        "visit_attendance": attendance,
        "attendance": attendance,
        "confirmed": 1,
        "seance_length": row["seance_length"],
        "length": row["seance_length"],
        "sms_before": 0,
        "sms_now": 0,
        "sms_now_text": "",
        "email_now": 0,
        "notified": 0,
        "master_request": 0,
        "api_id": row["api_id"],
        "from_url": "",
        "review_requested": 0,
        "visit_id": row["id"],
        "created_user_id": 0,
        "deleted": bool(row["deleted"]),
        "paid_full": 1 if row["prepaid"] else 0,
        "prepaid": bool(row["prepaid"]),
        "prepaid_confirmed": bool(row["prepaid"]),
        "last_change_date": row["changed_at"],
        "custom_color": "",
        "custom_font_color": "",
        "record_labels": [],
        "activity_id": 0,
        "custom_fields": [],
        "documents": [],
        "sms_remain_hours": 0,
        "email_remain_hours": 0,
    }


def _insert_record(conn, company_id: int, body: dict) -> int:
    staff_id = body.get("staff_id")
    services = body.get("services")
    client = body.get("client")
    if not isinstance(staff_id, int) or isinstance(staff_id, bool):
        _invalid("staff_id должен быть числом.")
    if not isinstance(services, list) or not services or not all(isinstance(item, dict) and isinstance(item.get("id"), int) for item in services):
        _invalid("services — непустой список объектов с id.")
    if not isinstance(client, dict) or not isinstance(client.get("phone"), str) or not isinstance(client.get("name"), str):
        _invalid("client должен содержать phone и name.")
    if not client["phone"] or not client["name"]:
        _invalid("client.phone и client.name не пустые.")
    when = _parse_when(body.get("datetime"))
    length = body.get("seance_length")
    if not isinstance(length, int) or isinstance(length, bool) or length <= 0:
        _invalid("seance_length должен быть длительностью в секундах.")
    save_if_busy = bool(body.get("save_if_busy", False))
    if conn.execute("SELECT id FROM staff WHERE company_id = ? AND id = ?", (company_id, staff_id)).fetchone() is None:
        _invalid("Сотрудник не найден.")
    service_id = services[0]["id"]
    if conn.execute("SELECT id FROM services WHERE company_id = ? AND id = ?", (company_id, service_id)).fetchone() is None:
        _invalid("Услуга не найдена.")
    if not save_if_busy and _overlaps(conn, company_id, staff_id, when, length, None):
        _invalid("Выбранное время занято или нерабочее.")
    client_id = _ensure_client(conn, company_id, client)
    record_id = conn.execute("SELECT COALESCE(MAX(id), 810000) + 1 AS n FROM records").fetchone()["n"]
    if record_id in RECORD_IDS.values():
        record_id += 1
    stamp = moment_iso(datetime.now(MOSCOW))
    attendance = body.get("attendance", 0)
    if not isinstance(attendance, int) or isinstance(attendance, bool):
        _invalid("attendance должен быть числом.")
    api_id = body.get("api_id") or ""
    if not isinstance(api_id, str):
        _invalid("api_id должен быть строкой.")
    comment = body.get("comment") or ""
    if not isinstance(comment, str):
        _invalid("comment должен быть строкой.")
    conn.execute(
        """
        INSERT INTO records (
            id, company_id, staff_id, client_id, service_id, starts_at, seance_length,
            comment, api_id, attendance, deleted, created_at, changed_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
        """,
        (record_id, company_id, staff_id, client_id, service_id, moment_iso(when), length, comment, api_id, attendance, stamp, stamp),
    )
    conn.commit()
    return record_id


def _apply_update(conn, company_id: int, record_id: int, body: dict):
    row = conn.execute(
        "SELECT * FROM records WHERE company_id = ? AND id = ?",
        (company_id, record_id),
    ).fetchone()
    if row is None or row["deleted"]:
        _fail(404, "Запись не найдена.")
    staff_id = body.get("staff_id", row["staff_id"])
    length = body.get("seance_length", row["seance_length"])
    if "datetime" in body:
        when = _parse_when(body.get("datetime"))
    else:
        when = datetime.fromisoformat(row["starts_at"])
    if not isinstance(staff_id, int) or isinstance(staff_id, bool):
        _invalid("staff_id должен быть числом.")
    if not isinstance(length, int) or isinstance(length, bool) or length <= 0:
        _invalid("seance_length должен быть длительностью в секундах.")
    save_if_busy = bool(body.get("save_if_busy", False))
    if not save_if_busy and _overlaps(conn, company_id, staff_id, when, length, record_id):
        _invalid("Выбранное время занято или нерабочее.")
    service_id = row["service_id"]
    if "services" in body:
        services = body["services"]
        if not isinstance(services, list) or not services or not isinstance(services[0], dict):
            _invalid("services — непустой список объектов с id.")
        service_id = services[0].get("id")
        if not isinstance(service_id, int):
            _invalid("services[].id должен быть числом.")
    client_id = row["client_id"]
    if "client" in body:
        client = body["client"]
        if not isinstance(client, dict):
            _invalid("client должен быть объектом.")
        client_id = _ensure_client(conn, company_id, {**_client_of(conn, client_id), **client})
    attendance = body.get("attendance", row["attendance"])
    if not isinstance(attendance, int) or isinstance(attendance, bool):
        _invalid("attendance должен быть числом.")
    api_id = body.get("api_id", row["api_id"])
    comment = body.get("comment", row["comment"])
    if not isinstance(api_id, str) or not isinstance(comment, str):
        _invalid("api_id и comment должны быть строками.")
    stamp = moment_iso(datetime.now(MOSCOW))
    conn.execute(
        """
        UPDATE records
        SET staff_id = ?, client_id = ?, service_id = ?, starts_at = ?, seance_length = ?,
            comment = ?, api_id = ?, attendance = ?, changed_at = ?
        WHERE id = ?
        """,
        (staff_id, client_id, service_id, moment_iso(when), length, comment, api_id, attendance, stamp, record_id),
    )
    conn.commit()
    return conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()


def _client_of(conn, client_id: int) -> dict:
    row = conn.execute("SELECT * FROM clients WHERE id = ?", (client_id,)).fetchone()
    return {"phone": row["phone"], "name": row["name"], "email": row["email"]}


def _ensure_client(conn, company_id: int, client: dict) -> int:
    phone = _digits(str(client.get("phone") or ""))
    name = str(client.get("name") or "").strip()
    email = str(client.get("email") or "")
    if not phone or not name:
        _invalid("client.phone и client.name не пустые.")
    found = conn.execute(
        "SELECT id FROM clients WHERE company_id = ? AND phone = ?",
        (company_id, phone),
    ).fetchone()
    if found:
        conn.execute(
            "UPDATE clients SET name = ?, email = ? WHERE id = ?",
            (name, email, found["id"]),
        )
        return found["id"]
    client_id = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 AS n FROM clients").fetchone()["n"]
    conn.execute(
        "INSERT INTO clients (id, company_id, name, phone, email) VALUES (?, ?, ?, ?, ?)",
        (client_id, company_id, name, phone, email),
    )
    return client_id


def _parse_when(value) -> datetime:
    if not isinstance(value, str) or not value.strip():
        _invalid("datetime должен быть строкой даты.")
    text = value.strip()
    if " " in text and "T" not in text:
        text = text.replace(" ", "T", 1)
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        _invalid("datetime не разобран.")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=MOSCOW)
    return parsed.astimezone(MOSCOW).replace(microsecond=0)


def _overlaps(conn, company_id, staff_id, start, length, ignore_id) -> bool:
    rows = conn.execute(
        """
        SELECT id, starts_at, seance_length FROM records
        WHERE company_id = ? AND staff_id = ? AND deleted = 0
        """,
        (company_id, staff_id),
    ).fetchall()
    end = start + timedelta(seconds=length)
    for row in rows:
        if ignore_id is not None and row["id"] == ignore_id:
            continue
        other = datetime.fromisoformat(row["starts_at"])
        other_end = other + timedelta(seconds=row["seance_length"])
        if start < other_end and other < end:
            return True
    return False


def _remove(app: FastAPI, company_id: int, record_id: int):
    with app.state.lock:
        row = app.state.conn.execute(
            "SELECT * FROM records WHERE company_id = ? AND id = ?",
            (company_id, record_id),
        ).fetchone()
        if row is None or row["deleted"]:
            return None
        stamp = moment_iso(datetime.now(MOSCOW))
        app.state.conn.execute(
            "UPDATE records SET deleted = 1, attendance = -1, changed_at = ? WHERE id = ?",
            (stamp, record_id),
        )
        app.state.conn.commit()
        row = app.state.conn.execute("SELECT * FROM records WHERE id = ?", (record_id,)).fetchone()
        payload = _record_body(app, row)
    _emit(app, company_id, "delete", payload)
    return payload


def _emit(app: FastAPI, company_id: int, status: str, record: dict) -> None:
    with app.state.lock:
        settings = _hooks(app.state.conn, company_id)
    if not settings.get("active") or not settings.get("record"):
        return
    payload = {
        "company_id": record["company_id"],
        "resource": "record",
        "resource_id": record["id"],
        "status": status,
        "data": record,
    }
    urls = [url for url in settings.get("urls") or [] if isinstance(url, str) and url]

    def send() -> None:
        for url in urls:
            try:
                code = app.state.deliver(url, payload)
            except Exception:
                code = 0
            _log(app, direction="out", method="POST", path=url, status=code, headers={}, body=payload)

    if app.state.inline_deliver:
        send()
    else:
        threading.Thread(target=send, daemon=True).start()


def _hooks(conn, company_id: int) -> dict:
    row = conn.execute("SELECT settings FROM hooks WHERE company_id = ?", (company_id,)).fetchone()
    if row is None:
        return {"urls": [], "active": 0, **{name: 0 for name in HOOK_FLAGS}}
    return json.loads(row["settings"])


def _validate_hooks(body: dict) -> dict:
    urls = body.get("urls")
    active = body.get("active")
    if not isinstance(urls, list) or not all(isinstance(url, str) and url.startswith(("http://", "https://")) for url in urls):
        _invalid("urls — список http(s) адресов.")
    if active not in (0, 1) or isinstance(active, bool):
        _invalid("active должен быть 0 или 1.")
    saved = {"urls": urls, "active": active}
    for name in HOOK_FLAGS:
        value = body.get(name, 0)
        if value not in (0, 1) or isinstance(value, bool):
            _invalid(f"{name} должен быть 0 или 1.")
        saved[name] = value
    return saved


def _urllib_deliver(url: str, payload: dict) -> int:
    raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = UrlRequest(
        url,
        data=raw,
        headers={"Content-Type": "application/json", "Accept": "application/json", "User-Agent": "yclients-emulator/1"},
        method="POST",
    )
    try:
        with urlopen(request, timeout=3) as response:
            response.read()
            return response.status
    except HTTPError as error:
        error.read()
        return error.code
    except (URLError, TimeoutError, OSError):
        return 0


def _query_ints(request: Request, name: str) -> list[int]:
    values = []
    for key, value in request.query_params.multi_items():
        if key == name or key == f"{name}[]":
            try:
                values.append(int(value))
            except ValueError:
                _invalid(f"{name} должен быть числом.")
    return values


def _seance_for(app: FastAPI, company_id: int, service_ids: list[int]) -> int:
    if not service_ids:
        return 1800
    with app.state.lock:
        row = app.state.conn.execute(
            "SELECT duration FROM services WHERE company_id = ? AND id = ?",
            (company_id, service_ids[0]),
        ).fetchone()
    if row is None:
        _fail(404, "Услуга не найдена.")
    return row["duration"]


def _staff_filter(conn, company_id: int, staff_id: str | None) -> list[int]:
    if staff_id in (None, "", "0"):
        rows = conn.execute("SELECT id FROM staff WHERE company_id = ?", (company_id,)).fetchall()
        return [row["id"] for row in rows]
    try:
        number = int(staff_id)
    except ValueError:
        _invalid("staff_id должен быть числом.")
    return [number]


def _month(date_text: str | None, seed_day: str) -> tuple[int, int]:
    if not date_text:
        year, month, _day = (int(part) for part in seed_day.split("-"))
        return year, month
    text = date_text.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        _invalid("date не разобран.")
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(MOSCOW)
    return parsed.year, parsed.month


def _free_starts(conn, company_id, staff_ids, day, seance: int) -> list[datetime]:
    found = []
    for staff_id in staff_ids:
        found.extend(_free_for_staff(conn, company_id, staff_id, day, seance))
    return sorted(set(found))


def _free_for_staff(conn, company_id, staff_id, day, seance: int) -> list[datetime]:
    # The demo staff works the whole day, so a slot about two hours from now stays inside the schedule.
    origin = datetime(day.year, day.month, day.day, tzinfo=MOSCOW)
    close = origin + timedelta(days=1)
    step = seance if seance >= 900 else 1800
    candidates = []
    cursor = origin
    while cursor + timedelta(seconds=seance) <= close:
        candidates.append(cursor)
        cursor += timedelta(seconds=step)
    rows = conn.execute(
        "SELECT starts_at FROM records WHERE company_id = ? AND staff_id = ?",
        (company_id, staff_id),
    ).fetchall()
    for row in rows:
        moment = datetime.fromisoformat(row["starts_at"]).astimezone(MOSCOW).replace(second=0, microsecond=0)
        if moment.date() == day:
            candidates.append(moment)
    free = []
    seen = set()
    for moment in candidates:
        if moment in seen:
            continue
        seen.add(moment)
        if _overlaps(conn, company_id, staff_id, moment, seance, None):
            continue
        free.append(moment)
    return free


def _log(app: FastAPI, **fields) -> None:
    with app.state.lock:
        app.state.conn.execute(
            """
            INSERT INTO api_log (at, direction, method, path, status, headers, body)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                moment_iso(datetime.now(MOSCOW)),
                fields["direction"],
                fields["method"],
                fields["path"],
                fields["status"],
                json.dumps(fields["headers"], ensure_ascii=False),
                json.dumps(fields["body"], ensure_ascii=False),
            ),
        )
        app.state.conn.execute(
            """
            DELETE FROM api_log WHERE id NOT IN (
                SELECT id FROM api_log ORDER BY id DESC LIMIT 200
            )
            """
        )
        app.state.conn.commit()


def _mask_headers(headers) -> dict:
    masked = {}
    for key, value in headers.items():
        if key.lower() == "authorization":
            masked[key] = _mask_authorization(value)
        else:
            masked[key] = value
    return masked


def _mask_authorization(value: str) -> str:
    match = _AUTH.fullmatch(value.strip())
    if not match:
        return "Bearer ***"

    def hide(token: str) -> str:
        if len(token) <= 6:
            return "***"
        return token[:3] + "***" + token[-2:]

    partner = hide(match.group(1))
    if match.group(2):
        return f"Bearer {partner}, User {hide(match.group(2))}"
    return f"Bearer {partner}"


def _redact_body(raw: bytes):
    if not raw:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw.decode("utf-8", errors="replace")[:2000]
    if isinstance(data, dict):
        hidden = dict(data)
        if "password" in hidden:
            hidden["password"] = "***"
        if "user_token" in hidden:
            hidden["user_token"] = "***"
        return hidden
    return data


_PREFIX = re.compile(r"^/[A-Za-z0-9._/-]*$")


def _normalize_prefix(raw: str) -> str:
    """Turn a public mount path into a prefix with no trailing slash.

    Empty means the journal is served at /. Anything that is not a single
    absolute path is ignored so a bad proxy header cannot rewrite links.
    """

    prefix = (raw or "").strip()
    if not prefix or prefix == "/":
        return ""
    if not prefix.startswith("/"):
        prefix = "/" + prefix
    prefix = prefix.rstrip("/")
    if not prefix or ".." in prefix.split("/") or "//" in prefix or _PREFIX.fullmatch(prefix) is None:
        return ""
    return prefix


def _public_prefix(request: Request, fallback: str) -> str:
    """Prefix for links on this request.

    Nginx sets X-Forwarded-Prefix when it strips the mount path. root_path
    covers uvicorn --root-path. YCLIENTS_EMULATOR_ROOT_PATH is the fallback
    when the page is always published under one prefix.
    """

    header = request.headers.get("x-forwarded-prefix")
    if header is not None and header.strip():
        return _normalize_prefix(header)
    scoped = request.scope.get("root_path") or ""
    if str(scoped).strip():
        return _normalize_prefix(str(scoped))
    return _normalize_prefix(fallback)


def _page(conn, company_id: int | None, date: str | None, seed_day: str, prefix: str = "") -> str:
    feed = _feed(conn, company_id, date, seed_day, prefix)
    companies = "".join(
        f"<a href=\"{prefix}/?company_id={item['id']}&date={feed['date']}\">{_esc(item['title'])}</a>"
        for item in feed["companies"]
    )
    script_prefix = json.dumps(prefix)
    return f"""<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Журнал YCLIENTS</title>
<style>
body {{ font: 15px/1.45 system-ui, sans-serif; margin: 0; color: #1c1917; background: #fafaf9; }}
header, main {{ padding: 1rem 1.25rem; }}
header {{ background: #1c1917; color: #fafaf9; }}
a {{ color: #c2410c; }}
header a {{ color: #fdba74; margin-right: 1rem; }}
table {{ border-collapse: collapse; width: 100%; background: white; }}
td, th {{ border-top: 1px solid #e7e5e4; text-align: left; vertical-align: top; padding: 0.4rem; }}
.gone {{ color: #78716c; text-decoration: line-through; }}
pre {{ white-space: pre-wrap; word-break: break-word; font: 12px/1.4 ui-monospace, monospace; margin: 0; }}
.log {{ margin-top: 1.5rem; }}
form.inline {{ display: inline; }}
</style>
</head>
<body>
<header>
<strong>Журнал записи</strong>
<p>Эмулятор API YCLIENTS. Отмена здесь шлёт вебхук записи, а лог показывает запросы, которые приложение шлёт на те же пути, что и живой api.yclients.ru.</p>
<nav>{companies}</nav>
</header>
<main>
<form method="get" action="{prefix}/">
<input type="hidden" name="company_id" value="{feed['company_id']}">
<label>Дата <input type="date" name="date" value="{feed['date']}"></label>
<button>Показать</button>
</form>
<div id="board">{feed['board_html']}</div>
<div class="log" id="log">{feed['log_html']}</div>
</main>
<script>
async function tick() {{
  const url = new URL({script_prefix} + '/journal/feed', location.origin);
  url.search = location.search;
  const response = await fetch(url);
  const body = await response.json();
  document.getElementById('board').innerHTML = body.board_html;
  document.getElementById('log').innerHTML = body.log_html;
}}
setInterval(tick, 1000);
</script>
</body>
</html>"""


def _feed(conn, company_id: int | None, date: str | None, seed_day: str, prefix: str = "") -> dict:
    companies = [dict(row) for row in conn.execute("SELECT id, title FROM companies ORDER BY id").fetchall()]
    chosen = company_id or (companies[0]["id"] if companies else 0)
    day = date or seed_day
    staff = conn.execute("SELECT * FROM staff WHERE company_id = ? ORDER BY id", (chosen,)).fetchall()
    records = conn.execute(
        """
        SELECT r.*, c.name AS client_name, s.title AS service_title, st.name AS staff_name
        FROM records r
        JOIN clients c ON c.id = r.client_id
        JOIN services s ON s.id = r.service_id
        JOIN staff st ON st.id = r.staff_id
        WHERE r.company_id = ? AND substr(r.starts_at, 1, 10) = ?
        ORDER BY r.starts_at, r.id
        """,
        (chosen, day),
    ).fetchall()
    by_staff: dict[int, list] = {row["id"]: [] for row in staff}
    public = []
    for row in records:
        by_staff.setdefault(row["staff_id"], []).append(row)
        public.append(
            {
                "id": row["id"],
                "staff_id": row["staff_id"],
                "client": row["client_name"],
                "service": row["service_title"],
                "starts_at": row["starts_at"],
                "deleted": bool(row["deleted"]),
                "api_id": row["api_id"],
            }
        )
    head = "".join(f"<th>{_esc(row['name'])}</th>" for row in staff)
    cells = []
    for row in staff:
        bits = []
        for record in by_staff.get(row["id"], []):
            when = record["starts_at"][11:16]
            label = f"{when} {_esc(record['client_name'])} — {_esc(record['service_title'])}"
            if record["deleted"]:
                bits.append(f"<div class=\"gone\">{label} · отменена</div>")
            else:
                bits.append(
                    f"<div>{label} "
                    f"<form class=\"inline\" method=\"post\" action=\"{prefix}/journal/cancel/{chosen}/{record['id']}?date={day}\">"
                    f"<button type=\"submit\">Отменить запись</button></form></div>"
                )
        cells.append("<td>" + ("".join(bits) or "<span>нет записей</span>") + "</td>")
    board = f"<table><thead><tr>{head}</tr></thead><tbody><tr>{''.join(cells)}</tr></tbody></table>"
    logs = conn.execute("SELECT * FROM api_log ORDER BY id DESC LIMIT 80").fetchall()
    log_rows = []
    structured = []
    for item in logs:
        structured.append(
            {
                "id": item["id"],
                "at": item["at"],
                "direction": item["direction"],
                "method": item["method"],
                "path": item["path"],
                "status": item["status"],
                "headers": json.loads(item["headers"]),
                "body": json.loads(item["body"]),
            }
        )
        kind = "вебхук →" if item["direction"] == "out" else "запрос"
        log_rows.append(
            "<tr><td>"
            + _esc(item["at"][11:19])
            + "</td><td>"
            + kind
            + "</td><td>"
            + _esc(item["method"])
            + "</td><td>"
            + _esc(item["path"])
            + "</td><td>"
            + _esc(str(item["status"]))
            + "</td><td><pre>"
            + _esc(item["headers"])
            + "</pre><pre>"
            + _esc(item["body"])
            + "</pre></td></tr>"
        )
    log_html = (
        "<h2>Журнал запросов</h2><table><thead><tr>"
        "<th>Время</th><th></th><th>Метод</th><th>Путь</th><th>Статус</th><th>Заголовки и тело</th>"
        "</tr></thead><tbody>"
        + "".join(log_rows)
        + "</tbody></table>"
    )
    return {
        "companies": companies,
        "company_id": chosen,
        "date": day,
        "records": public,
        "log": structured,
        "board_html": board,
        "log_html": log_html,
    }


def _esc(value) -> str:
    return (
        str(value)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def main() -> None:
    import uvicorn

    port = int(os.environ.get("YCLIENTS_EMULATOR_PORT", "8001"))
    database = os.environ.get("YCLIENTS_EMULATOR_DB", "yclients-emulator.sqlite")
    uvicorn.run(create_emulator(database), host="127.0.0.1", port=port)


if __name__ == "__main__":
    main()
