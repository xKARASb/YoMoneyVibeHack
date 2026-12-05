"""FastAPI app: synthetic YCLIENTS in SQLite, web chat, payment callback, case journal.

A real payment link is pending until the client pays. The visit moves only
after get_payment says succeeded. A dry-run confirm stays demo-paid and does
not move the visit.
"""

import contextvars
import html
import re
import uuid
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ranshe.channels import DeliveryLog, channel_for
from ranshe.clock import MOSCOW, format_moment, moment_iso
from ranshe.constraints import constraints_for_clients, load_constraints, save_constraint
from ranshe.db import Store, decimal_of, insert_businesses, parse_local, seed
from ranshe.errors import PrecheckError
from ranshe.config import server_env
from ranshe.classify import select_pool
from ranshe.facts import load_local_visits
from ranshe.guards import CHAT_CALL_BUDGET, MODEL_FALLBACK, TURN_CAP_REPLY, chat_calls, spend_chat_call
from ranshe.interpret import Decision, build_reader
from ranshe.models import Person
from ranshe.money import deposit_amount, money_string, rate_label
from ranshe.rebook import (
    REASON_EXPIRED,
    REASON_MISMATCH,
    REASON_MOVE,
    REASON_TAKEN,
    offer_deadline,
    reconcile_action,
    review_reason,
    transfer_visit,
)
from ranshe.schedule import default_fixture_path, load_businesses
from ranshe.story import invite_text
from ranshe.studio import register_studio, matching_requests
from ranshe.yclients_bridge import build_access
from ranshe.yclients_webhook import register_yclients_webhook
from ranshe.yookassa import HACKATHON_URL, build_payments

_CLOCK: contextvars.ContextVar = contextvars.ContextVar("ranshe_clock", default=None)
_STATUS = {
    "open": "открыто",
    "won": "учебная оплата",
    "rebooked": "перенесено",
    "expired": "тишина",
    "refund": "возврат",
    "review": "разбор",
}

_PAGE = """<!DOCTYPE html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
body {{ font: 16px/1.45 system-ui, sans-serif; margin: 2rem auto; max-width: 42rem; padding: 0 1rem; color: #1c1917; }}
a {{ color: #9a3412; }}
.message {{ border-top: 1px solid #e7e5e4; padding: 0.75rem 0; }}
.role {{ font-size: 0.85rem; color: #57534e; }}
form {{ margin: 1rem 0; }}
input[type=text] {{ width: 100%; padding: 0.4rem; }}
button {{ margin-top: 0.5rem; }}
.note {{ color: #57534e; font-size: 0.9rem; }}
table {{ border-collapse: collapse; width: 100%; }}
td, th {{ border-top: 1px solid #e7e5e4; text-align: left; vertical-align: top; padding: 0.35rem; }}
</style>
</head>
<body>
{body}
</body>
</html>
"""


def create_app(
    db_path: str,
    fixture_path: str | Path | None = None,
    *,
    now: datetime | None = None,
    env: dict | None = None,
    clock=None,
) -> FastAPI:
    fixture = Path(fixture_path or default_fixture_path())
    settings = env if env is not None else server_env()
    businesses = load_businesses(fixture, now=now)
    store = Store(db_path)
    seed(store.conn, businesses)
    app = FastAPI(title="Раньше")
    app.state.store = store
    app.state.env = settings
    app.state.gateway = build_payments(settings)
    app.state.reader = build_reader(settings)
    # Separate from the chat client: a test double on the reader must not consume this call.
    app.state.pool_completer = None if app.state.reader.completer is None else build_reader(settings).completer
    app.state.clock = clock or (lambda: datetime.now(MOSCOW))
    app.state.shop_id = str(settings.get("YOOKASSA_SHOP_ID") or "").strip()
    app.state.test_payments = bool(
        settings.get("YOOKASSA_MCP_URL", "").strip() == HACKATHON_URL
        and settings.get("YOOKASSA_MCP_TOKEN", "").strip() and app.state.shop_id
    )
    app.state.yclients = build_access(settings)

    @app.exception_handler(PrecheckError)
    async def precheck_error(_request: Request, exc: PrecheckError):
        return JSONResponse(status_code=400, content={"detail": str(exc)})

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/yclients/appointments")
    def list_appointments():
        with store.lock:
            rows = store.conn.execute(
                """
                SELECT a.id, a.business_id, b.kind, b.name AS business_name, a.client_id,
                       c.name AS client_name, a.service_id, a.specialist, a.starts_at, a.status, a.role
                FROM appointments a
                JOIN businesses b ON b.id = a.business_id
                JOIN clients c ON c.business_id = a.business_id AND c.id = a.client_id
                ORDER BY a.rowid
                """
            ).fetchall()
        return {"appointments": [dict(row) for row in rows]}

    @app.post("/yclients/appointments/{appointment_id}/cancel")
    async def cancel(appointment_id: str, request: Request):
        form = _is_form(request)
        with store.lock:
            payload = _cancel(store, app, appointment_id, str(request.base_url))
        if form:
            return RedirectResponse(f"/admin/cases/{payload['case_id']}", status_code=303)
        return payload

    @app.get("/chat/{dialogue_id}", response_class=HTMLResponse)
    def chat_page(dialogue_id: str):
        with store.lock:
            page = _chat_html(store, dialogue_id)
        return HTMLResponse(page)

    @app.post("/chat/{dialogue_id}/messages")
    async def post_message(dialogue_id: str, request: Request):
        form = _is_form(request)
        text = await _read_text(request)
        with store.lock:
            turn = _prepare_client_message(store, app, dialogue_id, text)
        if turn.decision is None:
            try:
                turn.decision = app.state.reader.respond(text, turn.context)
            except PrecheckError:
                turn.decision = Decision(None, "unavailable", MODEL_FALLBACK)
        with store.lock:
            payload = _finish_client_message(store, app, turn)
        if form:
            return RedirectResponse(f"/chat/{dialogue_id}", status_code=303)
        return payload

    @app.post("/payments/{payment_id}/confirm")
    async def confirm(payment_id: str, request: Request):
        form = _is_form(request)
        with store.lock:
            payload = _confirm(store, app, payment_id)
        if form:
            return RedirectResponse(f"/admin/cases/{payload['case_id']}", status_code=303)
        return payload

    @app.post("/cases/{case_id}/expire")
    def expire_case(case_id: str):
        with store.lock:
            return _expire(store, app, case_id)

    @app.post("/yclients/appointments/{appointment_id}/taken")
    def take_slot(appointment_id: str):
        with store.lock:
            return _take_slot(store, app, appointment_id)

    @app.get("/cases/{case_id}")
    def case_json(case_id: str):
        with store.lock:
            return _case_payload(store, app, case_id)

    @app.get("/admin", response_class=HTMLResponse)
    def admin():
        with store.lock:
            page = _admin_html(store, app.state.test_payments)
        return HTMLResponse(page)

    @app.post("/admin/test-payment")
    def start_test_payment(request: Request):
        if not app.state.test_payments:
            raise HTTPException(404)
        template = load_businesses(fixture, now=app.state.clock())[0]
        demo_id = "payment-demo-" + uuid.uuid4().hex
        slot = replace(template.freed, appointment_id=demo_id + "-slot")
        business = replace(
            template, id=demo_id, name="Тест оплаты ЮKassa", freed=slot,
            people=tuple(replace(p, has_telegram=False, phone=None, email="client@example.invalid")
                         for p in template.people),
            visits=tuple(replace(v, id=f"{demo_id}-{v.id}") for v in template.visits),
        )
        with store.lock, store.conn:
            insert_businesses(store.conn, (business,))
            case = _cancel(store, app, slot.appointment_id, str(request.base_url))
        return RedirectResponse("/chat/" + case["dialogues"][0]["id"], status_code=303)

    @app.get("/admin/cases/{case_id}", response_class=HTMLResponse)
    def admin_case(case_id: str):
        with store.lock:
            page = _admin_case_html(store, app, case_id)
        return HTMLResponse(page)

    register_studio(app, store, fixture, _cancel)
    register_yclients_webhook(app, store)
    return app


def _is_form(request: Request) -> bool:
    content_type = request.headers.get("content-type", "")
    return "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type


async def _read_text(request: Request) -> str:
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise HTTPException(400, "Тело сообщения должно быть объектом JSON.")
        text = payload.get("text", "")
    else:
        form = await request.form()
        text = form.get("text", "")
    if not isinstance(text, str) or not text.strip():
        raise HTTPException(400, "Пустое сообщение.")
    return text.strip()


def _page(title: str, body: str) -> str:
    return _PAGE.format(title=html.escape(title), body=body)


def _esc(value: str) -> str:
    return "<br>\n".join(html.escape(value).split("\n"))


def _use_clock(app) -> None:
    _CLOCK.set(app.state.clock)


def _moment_now() -> datetime:
    clock = _CLOCK.get()
    if clock is None:
        current = datetime.now(MOSCOW)
    else:
        current = clock() if callable(clock) else clock
    if current.tzinfo is None:
        raise PrecheckError("Часы без часового пояса.")
    return current.astimezone(MOSCOW).replace(microsecond=0)


def _now() -> str:
    return moment_iso(_moment_now())


def _deadline_passed(case) -> bool:
    raw = case["offer_expires_at"] if "offer_expires_at" in case.keys() else None
    if not raw:
        return False
    return _moment_now() >= parse_local(raw)


def _status_label(status: str) -> str:
    return _STATUS.get(status, status)


def _person_of(row) -> Person:
    return Person(
        id=row["id"],
        name=row["name"],
        has_telegram=bool(row["has_telegram"]),
        phone=row["phone"],
        email=row["email"],
        script=(),
    )


def _event(conn, case_id: str, kind: str, body: str, *, client_id=None, client_name=None, channel=None, mode=None):
    return conn.execute(
        """
        INSERT INTO events (case_id, kind, client_id, client_name, channel, mode, body, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (case_id, kind, client_id, client_name, channel, mode, body, _now()),
    ).lastrowid


def _message(conn, dialogue_id: str, role: str, body: str) -> None:
    conn.execute(
        "INSERT INTO messages (dialogue_id, role, body, created_at) VALUES (?, ?, ?, ?)",
        (dialogue_id, role, body, _now()),
    )


def _deliver(env, business_name: str, person: Person, channel: str, text: str, link: str | None, link_sent: bool):
    log = DeliveryLog(env)
    if channel == "telegram":
        mode = log.telegram(business_name, person, text)
        return mode, text
    if not link_sent:
        delivered = f"{text}\n\nДиалог в веб-чате: {link}"
        mode = log.mail(channel, person, delivered)
        return mode, delivered
    mode = log.web(person, text)
    return mode, text


def _cancel(store: Store, app: FastAPI, appointment_id: str, base_url: str) -> dict:
    _use_clock(app)
    conn = store.conn
    appointment = conn.execute(
        "SELECT * FROM appointments WHERE id = ?", (appointment_id,)
    ).fetchone()
    if appointment is None:
        raise HTTPException(404, "Запись не найдена.")
    if appointment["status"] == "cancelled":
        existing = conn.execute(
            "SELECT id FROM cases WHERE appointment_id = ?", (appointment_id,)
        ).fetchone()
        if existing:
            raise HTTPException(409, f"Запись уже отменена, дело {existing['id']}.")
        raise HTTPException(409, "Запись уже отменена.")
    if appointment["role"] != "freed":
        raise HTTPException(400, "В этом срезе отмена запускает дело только для освобождённого слота.")
    business = conn.execute(
        "SELECT * FROM businesses WHERE id = ?", (appointment["business_id"],)
    ).fetchone()
    service = conn.execute(
        "SELECT * FROM services WHERE business_id = ? AND id = ?",
        (business["id"], appointment["service_id"]),
    ).fetchone()
    client = conn.execute(
        "SELECT * FROM clients WHERE business_id = ? AND id = ?",
        (business["id"], appointment["client_id"]),
    ).fetchone()
    rate = decimal_of(business["deposit_rate"])
    price = decimal_of(service["price"])
    amount = deposit_amount(price, rate)
    slot = parse_local(appointment["starts_at"])
    if app.state.yclients is not None and not business["id"].startswith("payment-demo-"):
        visits = app.state.yclients.pool_visits(conn, business["id"], appointment_id, slot)
    else:
        visits = load_local_visits(conn, business["id"], appointment_id, slot)
    candidates = []
    excluded = []
    seen: set[str] = set()
    for visit in visits:
        if visit["client_id"] in seen:
            continue
        if visit["service_id"] != appointment["service_id"]:
            excluded.append((visit["client_id"], visit["name"], "другая услуга"))
            seen.add(visit["client_id"])
            continue
        if visit["client_id"] == appointment["client_id"]:
            excluded.append((visit["client_id"], visit["name"], "клиент отменённой записи"))
            seen.add(visit["client_id"])
            continue
        if parse_local(visit["starts_at"]) <= slot:
            excluded.append((visit["client_id"], visit["name"], "визит не позже слота"))
            seen.add(visit["client_id"])
            continue
        seen.add(visit["client_id"])
        candidates.append(visit)
    studio = business["id"].startswith("payment-demo-studio-")
    if studio:
        eligible = matching_requests(conn, business["id"], slot, _moment_now())
        candidates = [visit for visit in candidates if visit["client_id"] in eligible]
    slot_fact = {
        "appointment_id": appointment_id,
        "starts_at": moment_iso(slot),
        "weekday": slot.astimezone(MOSCOW).weekday(),
        "service_id": service["id"],
        "service_name": service["name"],
        "duration_minutes": service["duration_minutes"],
        "specialist": appointment["specialist"],
    }
    pool, pool_source, decisions = select_pool(app.state.pool_completer, slot_fact, candidates)
    if pool_source == "rule" and not studio and len(pool) < 3:
        raise PrecheckError("В пуле должно быть несколько клиентов на один слот.")
    case_id = "case-" + uuid.uuid4().hex[:12]
    conn.execute(
        "UPDATE appointments SET status = 'cancelled' WHERE id = ?",
        (appointment_id,),
    )
    conn.execute(
        """
        INSERT INTO cases (
            id, business_id, appointment_id, status, winner_client_id, created_at, offer_expires_at, pool_source
        ) VALUES (?, ?, ?, 'open', NULL, ?, ?, ?)
        """,
        (
            case_id,
            business["id"],
            appointment_id,
            _now(),
            moment_iso(offer_deadline(_moment_now())),
            pool_source,
        ),
    )
    for client_id, name, reason in excluded:
        conn.execute(
            "INSERT INTO exclusions (case_id, name, reason) VALUES (?, ?, ?)",
            (case_id, name, reason),
        )
        _remember_choice(conn, case_id, client_id, name, False, reason, "rule")
    for decision in decisions:
        if decision["include"]:
            continue
        conn.execute(
            "INSERT INTO exclusions (case_id, name, reason) VALUES (?, ?, ?)",
            (case_id, decision["name"], decision["reason"]),
        )
    for decision in decisions:
        _remember_choice(
            conn,
            case_id,
            decision["client_id"],
            decision["name"],
            decision["include"],
            decision["reason"],
            pool_source,
        )
    choice_text = "; ".join(
        f"{item['name']} {'в пуле' if item['include'] else 'не в пуле'} — {item['reason']}"
        for item in decisions
    )
    _event(
        conn,
        case_id,
        "pool",
        f"{pool_source}: {choice_text}" if choice_text else pool_source,
        channel="yclients",
        mode=pool_source,
    )
    _event(
        conn,
        case_id,
        "cancel",
        f"{client['name']} отменил запись {appointment_id}.",
        client_id=client["id"],
        client_name=client["name"],
        channel="yclients",
        mode="synthetic",
    )
    base = base_url.rstrip("/")
    for position, visit in enumerate(pool):
        person = Person(
            id=visit["client_id"],
            name=visit["name"],
            has_telegram=bool(visit["has_telegram"]),
            phone=visit["phone"],
            email=visit["email"],
            script=(),
        )
        channel = channel_for(person)
        dialogue_id = f"{case_id}-{person.id}"
        link = None if channel == "telegram" else f"{base}/chat/{dialogue_id}"
        conn.execute(
            """
            INSERT INTO dialogues (id, case_id, client_id, channel, link, position, link_sent)
            VALUES (?, ?, ?, ?, ?, ?, 0)
            """,
            (dialogue_id, case_id, person.id, channel, link, position),
        )
        text = invite_text(
            business_name=business["name"],
            slot=slot,
            service_name=service["name"],
            specialist=appointment["specialist"],
            later=parse_local(visit["starts_at"]),
            client_name=person.name,
            rate=rate,
            price=price,
            amount=amount,
        )
        mode, delivered = _deliver(app.state.env, business["name"], person, channel, text, link, False)
        _message(conn, dialogue_id, "agent", text)
        if channel != "telegram":
            conn.execute("UPDATE dialogues SET link_sent = 1 WHERE id = ?", (dialogue_id,))
        _event(
            conn,
            case_id,
            "open",
            delivered,
            client_id=person.id,
            client_name=person.name,
            channel=channel,
            mode=mode,
        )
    conn.commit()
    return _case_payload(store, app, case_id)


def _remember_choice(conn, case_id: str, client_id: str, name: str, include: bool, reason: str, source: str) -> None:
    conn.execute(
        """
        INSERT INTO pool_choices (case_id, client_id, name, include, reason, source)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (case_id, client_id, name, 1 if include else 0, reason, source),
    )


class _Turn:
    def __init__(self, **fields):
        self.__dict__.update(fields)


def _prepare_client_message(store: Store, app: FastAPI, dialogue_id: str, text: str) -> _Turn:
    """Save the client line and decide whether a model call is still allowed.

    The model call itself happens after this returns, without the store lock.
    """
    _use_clock(app)
    conn = store.conn
    dialogue = conn.execute("SELECT * FROM dialogues WHERE id = ?", (dialogue_id,)).fetchone()
    if dialogue is None:
        raise HTTPException(404, "Диалог не найден.")
    case = conn.execute("SELECT * FROM cases WHERE id = ?", (dialogue["case_id"],)).fetchone()
    _check_test_shop(app, case)
    business = conn.execute("SELECT * FROM businesses WHERE id = ?", (case["business_id"],)).fetchone()
    client = conn.execute(
        "SELECT * FROM clients WHERE business_id = ? AND id = ?",
        (business["id"], dialogue["client_id"]),
    ).fetchone()
    person = _person_of(client)
    visit = conn.execute(
        """
        SELECT * FROM appointments
        WHERE business_id = ? AND client_id = ? AND status = 'booked' AND role = 'visit'
        ORDER BY starts_at LIMIT 1
        """,
        (business["id"], person.id),
    ).fetchone()
    appointment = conn.execute(
        "SELECT * FROM appointments WHERE id = ?", (case["appointment_id"],)
    ).fetchone()
    service = conn.execute(
        "SELECT * FROM services WHERE business_id = ? AND id = ?",
        (business["id"], appointment["service_id"]),
    ).fetchone()
    _message(conn, dialogue_id, "client", text)
    client_event_id = _event(
        conn,
        case["id"],
        "client",
        text,
        client_id=person.id,
        client_name=person.name,
        channel=dialogue["channel"],
        mode="web-chat" if dialogue["channel"] != "telegram" else "telegram",
    )
    slot = parse_local(appointment["starts_at"])
    later = parse_local(visit["starts_at"]) if visit else None
    payment_id = None
    confirmation_url = None
    if case["winner_client_id"] and case["winner_client_id"] != person.id:
        reply = _slot_gone_text(person.name, slot, later)
        intent = "slot_gone"
    elif case["winner_client_id"] == person.id:
        reply = f"{person.name}, это время уже за вами."
        intent = "winner"
    elif case["status"] == "review":
        reply = _review_reply(person.name)
        intent = "review"
    elif appointment["status"] != "cancelled":
        reply = _slot_gone_text(person.name, slot, later)
        intent = "slot_gone"
    elif case["status"] == "expired" or _deadline_passed(case):
        _mark_expired(conn, case)
        reply = _silence_reply(person.name, slot, later)
        intent = "expired"
    else:
        intent, reply = "open", ""

    payment = conn.execute(
        "SELECT client_id, status FROM payments WHERE case_id = ?", (case["id"],)
    ).fetchone()
    if (intent == "open" and payment and payment["client_id"] != person.id
            and payment["status"] in {"creating", "pending", "demo-paid"}):
        intent = "payment_in_progress"
        reply = (
            f"Окно на {format_moment(slot)} сейчас оплачивает другой клиент. "
            "Ваша прежняя запись сохранена."
        )

    reader = app.state.reader
    context = None
    if reader.completer is not None and intent != "payment_in_progress":
        # The latest client message is already saved and is sent separately.
        recent = conn.execute(
            "SELECT role, body FROM messages WHERE dialogue_id = ? ORDER BY id DESC LIMIT 20 OFFSET 1",
            (dialogue_id,),
        ).fetchall()
        price = decimal_of(service["price"])
        rate = decimal_of(business["deposit_rate"])
        context = {
            "business": business["name"], "service": service["name"],
            "specialist": appointment["specialist"], "duration_minutes": service["duration_minutes"],
            "price": money_string(price), "deposit": money_string(deposit_amount(price, rate)),
            "currency": service["currency"], "deposit_rate": rate_label(rate),
            "offered_time": format_moment(slot), "current_time_of_visit": format_moment(later) if later else None,
            "offered_start": slot.astimezone(MOSCOW).strftime("%Y-%m-%d %H:%M"),
            "current_start": later.astimezone(MOSCOW).strftime("%Y-%m-%d %H:%M") if later else None,
            "now": format_moment(_moment_now()),
            "payment_available": payment is None or payment["client_id"] == person.id,
            "payment_status": payment["status"] if payment and payment["client_id"] == person.id else None,
            "offer_status": intent,
            "status_detail": reply or (
                f"{person.name}, ссылка на оплату этого времени уже выдана. Вторую ссылку не отправляю."
                if payment and payment["client_id"] != person.id else ""
            ),
            "constraints": load_constraints(conn, business["id"], person.id, _moment_now()),
            "history": [
                {"role": row["role"], "text": re.sub(r"https?://\S+", "[ссылка]", row["body"])[:800]}
                for row in reversed(recent)
            ],
        }
    decision = None
    if intent == "payment_in_progress" or reader.completer is None:
        try:
            decision = Decision() if intent == "payment_in_progress" else reader.respond(text, context)
        except PrecheckError:
            decision = Decision(None, "unavailable", MODEL_FALLBACK)
    elif chat_calls(conn, case["id"]) >= CHAT_CALL_BUDGET:
        decision = Decision(None, "local", TURN_CAP_REPLY)
    else:
        spend_chat_call(conn, case["id"])
    conn.commit()
    return _Turn(
        dialogue_id=dialogue_id, text=text, dialogue=dialogue, case=case, business=business,
        person=person, service=service, appointment=appointment, slot=slot, later=later,
        client_event_id=client_event_id, intent=intent, reply=reply, context=context, decision=decision,
    )


def _finish_client_message(store: Store, app: FastAPI, turn: _Turn) -> dict:
    _use_clock(app)
    conn = store.conn
    decision = turn.decision or Decision(None, "unavailable", MODEL_FALLBACK)
    intent, reply = turn.intent, turn.reply
    person, slot, later = turn.person, turn.slot, turn.later
    payment_id = None
    confirmation_url = None
    link_already_out = False
    if intent == "open":
        payment = conn.execute(
            "SELECT client_id, status FROM payments WHERE case_id = ?",
            (turn.case["id"],),
        ).fetchone()
        if (payment and payment["client_id"] != person.id
                and payment["status"] in {"creating", "pending", "demo-paid"}):
            intent = "payment_in_progress"
            link_already_out = True
            reply = (
                f"Окно на {format_moment(slot)} сейчас оплачивает другой клиент. "
                "Ваша прежняя запись сохранена."
            )
    expired_during_reply = intent == "open" and _mark_expired(conn, turn.case)
    if expired_during_reply:
        intent, reply = "expired", _silence_reply(person.name, slot, later)
    can_accept = intent == "open"
    if can_accept:
        intent = decision.action
    if decision.constraint:
        save_constraint(conn, turn.business["id"], person.id, decision.constraint, _moment_now())
    conn.execute(
        "UPDATE events SET reply_intent = ?, reply_source = ? WHERE id = ?",
        (decision.action if can_accept else None, decision.source, turn.client_event_id),
    )
    if can_accept:
        if intent == "decline":
            when = format_moment(later) if later else "вашу запись"
            reply = decision.reply or f"Хорошо, {person.name}. Запись на {when} остаётся."
        elif intent == "agree":
            payment_id, confirmation_url, reply = _agree(
                store, app, turn.case, turn.business, turn.service, turn.appointment,
                person, turn.dialogue, slot,
            )
        else:
            reply = decision.reply or f"Для переноса доступно {format_moment(slot)}. Вам подходит это время?"
    elif (not link_already_out and not expired_during_reply and decision.action is None
            and decision.reply and decision.source != "unavailable"):
        # Closed offers can answer questions, but cannot create a payment or reopen the slot.
        reply = decision.reply
    mode, delivered = _outbound(store, app, turn.dialogue, turn.business["name"], person, reply)
    _message(conn, turn.dialogue_id, "agent", reply)
    _event(
        conn,
        turn.case["id"],
        "agent",
        delivered,
        client_id=person.id,
        client_name=person.name,
        channel=turn.dialogue["channel"],
        mode=mode,
    )
    conn.commit()
    return {
        "dialogue_id": turn.dialogue_id,
        "intent": intent,
        "reply": reply,
        "payment_id": payment_id,
        "confirmation_url": confirmation_url,
    }


def _check_test_shop(app, case) -> None:
    if (case["business_id"].startswith("payment-demo-") and not app.state.test_payments
            and not (case["business_id"].startswith("payment-demo-studio-") and app.state.gateway.mode == "dry-run")):
        raise HTTPException(409, "Для этого диалога требуется тестовый магазин хакатона.")


def _agree(store, app, case, business, service, appointment, person, dialogue, slot) -> tuple[str | None, str | None, str]:
    conn = store.conn
    if case["status"] == "review":
        return None, None, _review_reply(person.name)
    existing = conn.execute("SELECT * FROM payments WHERE case_id = ?", (case["id"],)).fetchone()
    rate = decimal_of(business["deposit_rate"])
    price = decimal_of(service["price"])
    amount = deposit_amount(price, rate)
    if existing and existing["status"] in {"refused", "failed"}:
        _send_to_review(
            conn,
            app,
            case,
            person,
            dialogue,
            existing["id"],
            review_reason("Повторный запрос ссылки не создаёт второй платёж."),
        )
        return None, None, _review_reply(person.name)
    if existing and existing["status"] == "creating" and not existing["confirmation_url"]:
        _send_to_review(
            conn,
            app,
            case,
            person,
            dialogue,
            existing["id"],
            review_reason("Ответ создания платежа не получен. Второй платёж не создаю."),
        )
        return None, None, _review_reply(person.name)
    if existing and existing["status"] in {"creating", "pending", "demo-paid", "succeeded", "refund-due"}:
        if existing["client_id"] == person.id and existing["confirmation_url"]:
            return existing["id"], existing["confirmation_url"], _pay_reply(
                person.name, slot, rate, amount, existing["confirmation_url"]
            )
        return None, None, (
            f"{person.name}, ссылка на оплату этого времени уже выдана. Вторую ссылку не отправляю."
        )
    local_id = existing["id"] if existing else "pay-" + uuid.uuid4().hex[:12]
    if existing:
        conn.execute(
            """
            UPDATE payments
            SET client_id = ?, amount = ?, mode = ?, external_id = NULL, confirmation_url = NULL, status = 'creating'
            WHERE id = ?
            """,
            (person.id, money_string(amount), app.state.gateway.mode, local_id),
        )
    else:
        conn.execute(
            """
            INSERT INTO payments (
                id, case_id, client_id, amount, currency, mode, external_id, confirmation_url, status
            ) VALUES (?, ?, ?, ?, 'RUB', ?, NULL, NULL, 'creating')
            """,
            (local_id, case["id"], person.id, money_string(amount), app.state.gateway.mode),
        )
    conn.commit()
    try:
        created = app.state.gateway.create_payment(
            business_id=business["id"],
            service_name=service["name"],
            price=price,
            rate=rate,
            amount=amount,
        )
    except PrecheckError as error:
        _send_to_review(conn, app, case, person, dialogue, local_id, _public_failure(app, error))
        return None, None, _review_reply(person.name)
    except Exception:
        conn.execute(
            "UPDATE payments SET status = 'refused', confirmation_url = NULL WHERE id = ?",
            (local_id,),
        )
        conn.execute(
            """
            UPDATE cases SET status = 'review'
            WHERE id = ? AND status = 'open' AND winner_client_id IS NULL
            """,
            (case["id"],),
        )
        conn.commit()
        raise
    link_ok = created.mode == "dry-run" or created.status in {"pending", "waiting_for_capture"}
    if created.amount != amount or not link_ok:
        _send_to_review(
            conn,
            app,
            case,
            person,
            dialogue,
            local_id,
            review_reason("Платёж не в статусе pending или сумма не совпала. Слот не занят."),
        )
        return None, None, _review_reply(person.name)
    conn.execute(
        """
        UPDATE payments
        SET status = 'pending', mode = ?, external_id = ?, confirmation_url = ?
        WHERE id = ?
        """,
        (created.mode, created.payment_id, created.url, local_id),
    )
    _event(
        conn,
        case["id"],
        "payment_link",
        created.url,
        client_id=person.id,
        client_name=person.name,
        channel=dialogue["channel"],
        mode=created.mode,
    )
    return local_id, created.url, _pay_reply(person.name, slot, rate, amount, created.url)


def _pay_reply(name: str, slot: datetime, rate: Decimal, amount: Decimal, url: str) -> str:
    return (
        f"{name}, аванс за запись на {format_moment(slot)} — "
        f"{money_string(amount)} ₽ ({rate_label(rate)}).\n"
        f"Ссылка на оплату: {url}"
    )


def _outbound(store, app, dialogue, business_name, person, text):
    link_sent = bool(dialogue["link_sent"])
    mode, delivered = _deliver(
        app.state.env,
        business_name,
        person,
        dialogue["channel"],
        text,
        dialogue["link"],
        link_sent,
    )
    if dialogue["channel"] != "telegram" and not link_sent:
        store.conn.execute("UPDATE dialogues SET link_sent = 1 WHERE id = ?", (dialogue["id"],))
    return mode, delivered


def _confirm(store: Store, app: FastAPI, payment_id: str) -> dict:
    _use_clock(app)
    conn = store.conn
    payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if payment is None:
        raise HTTPException(404, "Платёж не найден.")
    case = conn.execute("SELECT * FROM cases WHERE id = ?", (payment["case_id"],)).fetchone()
    _check_test_shop(app, case)
    if payment["status"] == "demo-paid" and case["winner_client_id"] == payment["client_id"]:
        return _case_payload(store, app, case["id"])
    if (
        payment["status"] == "succeeded"
        and case["status"] == "rebooked"
        and case["winner_client_id"] == payment["client_id"]
    ):
        return _case_payload(store, app, case["id"])
    existing_refund = conn.execute(
        "SELECT id FROM refund_cases WHERE payment_id = ?", (payment_id,)
    ).fetchone()
    if existing_refund:
        return _case_payload(store, app, case["id"])
    if payment["status"] == "void":
        return _case_payload(store, app, case["id"])
    business = conn.execute("SELECT * FROM businesses WHERE id = ?", (case["business_id"],)).fetchone()
    appointment = conn.execute(
        "SELECT * FROM appointments WHERE id = ?", (case["appointment_id"],)
    ).fetchone()
    client = conn.execute(
        "SELECT * FROM clients WHERE business_id = ? AND id = ?",
        (business["id"], payment["client_id"]),
    ).fetchone()
    person = _person_of(client)
    service = conn.execute(
        "SELECT * FROM services WHERE business_id = ? AND id = ?",
        (business["id"], appointment["service_id"]),
    ).fetchone()
    if payment["mode"] == "dry-run":
        return _confirm_demo(store, app, payment, case, business, appointment, person)
    if payment["status"] not in {"pending", "succeeded"}:
        raise HTTPException(409, "Платёж ещё нельзя сверять. Слот не занят.")
    remote = app.state.gateway.get_payment(payment["external_id"] or "")
    deposit = deposit_amount(decimal_of(service["price"]), decimal_of(business["deposit_rate"]))
    action = reconcile_action(
        status=remote.status,
        amount=remote.amount,
        currency=remote.currency,
        deposit=deposit,
        stored=decimal_of(payment["amount"]),
        remote_shop=remote.shop_id,
        expected_shop=app.state.shop_id,
        remote_url=remote.url or "",
        stored_url=payment["confirmation_url"] or "",
    )
    if remote.payment_id and payment["external_id"] and remote.payment_id != payment["external_id"]:
        action = "refund" if remote.status == "succeeded" else "reject"
    if action == "wait":
        return _case_payload(store, app, case["id"])
    if action == "reject":
        if remote.status == "canceled":
            conn.execute("UPDATE payments SET status = 'canceled' WHERE id = ?", (payment_id,))
            conn.commit()
        raise HTTPException(409, "Оплата не подтверждена. Слот не занят.")
    reason = REASON_MISMATCH if action == "refund" else _why_not_move(conn, case, appointment, person.id)
    if reason:
        _finish_refund(store, app, case, business, payment, person, reason)
        return _case_payload(store, app, case["id"])
    visit = _booked_visit(conn, business["id"], person.id)
    if visit is None or not transfer_visit(
        conn, freed_id=appointment["id"], visit_id=visit["id"], client_id=person.id
    ):
        _finish_refund(store, app, case, business, payment, person, REASON_MOVE)
        return _case_payload(store, app, case["id"])
    if app.state.yclients is not None and not business["id"].startswith("payment-demo-"):
        try:
            app.state.yclients.move_visit(
                business_id=business["id"],
                visit_id=visit["id"],
                starts_at=parse_local(appointment["starts_at"]),
                specialist=appointment["specialist"],
                seance_length=int(service["duration_minutes"]) * 60,
            )
        except PrecheckError:
            conn.rollback()
            _finish_refund(store, app, case, business, payment, person, REASON_MOVE)
            return _case_payload(store, app, case["id"])
    try:
        conn.execute("UPDATE payments SET status = 'succeeded' WHERE id = ?", (payment_id,))
        conn.execute(
            "UPDATE cases SET status = 'rebooked', winner_client_id = ? WHERE id = ?",
            (person.id, case["id"]),
        )
        slot = parse_local(appointment["starts_at"])
        dialogue = _dialogue_for(conn, case["id"], person.id)
        reply = (
            f"{person.name}, оплата сверена. Запись перенесена на {format_moment(slot)}. "
            "Прежнее время снято."
        )
        mode, delivered = _outbound(store, app, dialogue, business["name"], person, reply)
        _message(conn, dialogue["id"], "agent", reply)
        _event(
            conn,
            case["id"],
            "rebook",
            delivered,
            client_id=person.id,
            client_name=person.name,
            channel=dialogue["channel"],
            mode="succeeded",
        )
        _tell_others_gone(store, app, case, business, person.id, slot)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return _case_payload(store, app, case["id"])


def _confirm_demo(store, app, payment, case, business, appointment, person) -> dict:
    """Count a dry-run as a demo win. Never mark it succeeded and never move the visit."""
    conn = store.conn
    if payment["status"] not in {"pending", "demo-paid"}:
        raise HTTPException(409, "Платёж ещё нельзя подтвердить.")
    if case["winner_client_id"] and case["winner_client_id"] != person.id:
        raise HTTPException(409, "Время уже занято другим клиентом.")
    slot = parse_local(appointment["starts_at"])
    blocked = (
        _deadline_passed(case)
        or case["status"] in {"expired", "review", "refund"}
        or appointment["status"] != "cancelled"
    )
    if blocked:
        conn.execute(
            "UPDATE payments SET status = 'void' WHERE id = ? AND status = 'pending'",
            (payment["id"],),
        )
        dialogue = _dialogue_for(conn, case["id"], person.id)
        if _deadline_passed(case) or case["status"] == "expired":
            _mark_expired(conn, case)
            visit = _booked_visit(conn, business["id"], person.id)
            later = parse_local(visit["starts_at"]) if visit else None
            reply = _silence_reply(person.name, slot, later)
            kind = "silence"
        else:
            visit = _booked_visit(conn, business["id"], person.id)
            later = parse_local(visit["starts_at"]) if visit else None
            reply = (
                f"{_slot_gone_text(person.name, slot, later)} "
                "Учебную оплату не засчитываю, деньги не списывались."
            )
            kind = "slot_taken"
        mode, delivered = _outbound(store, app, dialogue, business["name"], person, reply)
        _message(conn, dialogue["id"], "agent", reply)
        _event(
            conn,
            case["id"],
            kind,
            delivered,
            client_id=person.id,
            client_name=person.name,
            channel=dialogue["channel"],
            mode="dry-run",
        )
        conn.commit()
        return _case_payload(store, app, case["id"])
    conn.execute("UPDATE payments SET status = 'demo-paid' WHERE id = ?", (payment["id"],))
    conn.execute(
        "UPDATE cases SET status = 'won', winner_client_id = ? WHERE id = ?",
        (person.id, case["id"]),
    )
    dialogue = _dialogue_for(conn, case["id"], person.id)
    note = "Учебный прогон: оплату засчитали первой, денег через ЮKassa не списывали."
    reply = f"{note} {person.name}, время {format_moment(slot)} в этом сценарии за вами."
    mode, delivered = _outbound(store, app, dialogue, business["name"], person, reply)
    _message(conn, dialogue["id"], "agent", reply)
    _event(
        conn,
        case["id"],
        "payment",
        delivered,
        client_id=person.id,
        client_name=person.name,
        channel=dialogue["channel"],
        mode="demo-paid",
    )
    _tell_others_gone(store, app, case, business, person.id, slot)
    conn.commit()
    return _case_payload(store, app, case["id"])


def _why_not_move(conn, case, appointment, client_id: str) -> str | None:
    if case["winner_client_id"] and case["winner_client_id"] != client_id:
        return REASON_TAKEN
    if case["status"] == "expired" or _deadline_passed(case):
        return REASON_EXPIRED
    if appointment["status"] != "cancelled":
        return REASON_TAKEN
    visit = _booked_visit(conn, appointment["business_id"], client_id)
    if visit is None:
        return REASON_MOVE
    return None


def _finish_refund(store, app, case, business, payment, person, reason: str) -> None:
    conn = store.conn
    _open_refund(conn, case, payment, person, reason)
    dialogue = _dialogue_for(conn, case["id"], person.id)
    reply = (
        f"{person.name}, оплату увидели, но перенос не записан. "
        "Прежняя запись остаётся. Случай возврата открыт для администратора."
    )
    mode, delivered = _outbound(store, app, dialogue, business["name"], person, reply)
    _message(conn, dialogue["id"], "agent", reply)
    _event(
        conn,
        case["id"],
        "agent",
        delivered,
        client_id=person.id,
        client_name=person.name,
        channel=dialogue["channel"],
        mode=mode,
    )
    conn.commit()


def _open_refund(conn, case, payment, person, reason: str) -> str:
    found = conn.execute(
        "SELECT id FROM refund_cases WHERE payment_id = ?", (payment["id"],)
    ).fetchone()
    if found:
        return found["id"]
    refund_id = "refund-" + uuid.uuid4().hex[:12]
    conn.execute(
        """
        INSERT INTO refund_cases (
            id, case_id, payment_id, business_id, client_id, amount, currency, reason, status, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)
        """,
        (
            refund_id,
            case["id"],
            payment["id"],
            case["business_id"],
            person.id,
            payment["amount"],
            payment["currency"],
            reason,
            _now(),
        ),
    )
    conn.execute("UPDATE payments SET status = 'refund-due' WHERE id = ?", (payment["id"],))
    conn.execute(
        "UPDATE cases SET status = 'refund' WHERE id = ? AND status IN ('open', 'expired')",
        (case["id"],),
    )
    _event(
        conn,
        case["id"],
        "refund",
        reason,
        client_id=person.id,
        client_name=person.name,
        mode="refund-due",
    )
    return refund_id


def _booked_visit(conn, business_id: str, client_id: str):
    return conn.execute(
        """
        SELECT * FROM appointments
        WHERE business_id = ? AND client_id = ? AND status = 'booked' AND role = 'visit'
        ORDER BY starts_at LIMIT 1
        """,
        (business_id, client_id),
    ).fetchone()


def _dialogue_for(conn, case_id: str, client_id: str):
    return conn.execute(
        "SELECT * FROM dialogues WHERE case_id = ? AND client_id = ?",
        (case_id, client_id),
    ).fetchone()


def _tell_others_gone(store, app, case, business, winner_id: str, slot: datetime) -> None:
    conn = store.conn
    others = conn.execute(
        "SELECT * FROM dialogues WHERE case_id = ? AND client_id != ? ORDER BY position",
        (case["id"], winner_id),
    ).fetchall()
    for other in others:
        other_client = conn.execute(
            "SELECT * FROM clients WHERE business_id = ? AND id = ?",
            (business["id"], other["client_id"]),
        ).fetchone()
        other_person = _person_of(other_client)
        visit = conn.execute(
            """
            SELECT * FROM appointments
            WHERE business_id = ? AND client_id = ? AND role = 'visit'
            ORDER BY starts_at LIMIT 1
            """,
            (business["id"], other_person.id),
        ).fetchone()
        later = parse_local(visit["starts_at"]) if visit else None
        gone = _slot_gone_text(other_person.name, slot, later)
        gone_mode, gone_delivered = _outbound(store, app, other, business["name"], other_person, gone)
        _message(conn, other["id"], "agent", gone)
        _event(
            conn,
            case["id"],
            "slot_gone",
            gone_delivered,
            client_id=other_person.id,
            client_name=other_person.name,
            channel=other["channel"],
            mode=gone_mode,
        )


def _mark_expired(conn, case) -> bool:
    if case["status"] != "open" or not _deadline_passed(case):
        return False
    conn.execute(
        "UPDATE cases SET status = 'expired' WHERE id = ? AND status = 'open'",
        (case["id"],),
    )
    conn.execute(
        """
        UPDATE payments SET status = 'void'
        WHERE case_id = ? AND mode = 'dry-run' AND status = 'pending'
        """,
        (case["id"],),
    )
    _event(conn, case["id"], "silence", "Срок предложения вышел. Ответа не было, слот не занят.")
    return True


def _expire(store: Store, app: FastAPI, case_id: str) -> dict:
    _use_clock(app)
    conn = store.conn
    case = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if case is None:
        raise HTTPException(404, "Дело не найдено.")
    if case["status"] in {"expired", "won", "rebooked", "review", "refund"}:
        return _case_payload(store, app, case_id)
    if not _deadline_passed(case):
        raise HTTPException(409, "Срок предложения ещё не вышел.")
    business = conn.execute("SELECT * FROM businesses WHERE id = ?", (case["business_id"],)).fetchone()
    _mark_expired(conn, case)
    appointment = conn.execute(
        "SELECT * FROM appointments WHERE id = ?", (case["appointment_id"],)
    ).fetchone()
    slot = parse_local(appointment["starts_at"])
    dialogues = conn.execute(
        "SELECT * FROM dialogues WHERE case_id = ? ORDER BY position", (case_id,)
    ).fetchall()
    for dialogue in dialogues:
        client = conn.execute(
            "SELECT * FROM clients WHERE business_id = ? AND id = ?",
            (business["id"], dialogue["client_id"]),
        ).fetchone()
        person = _person_of(client)
        visit = _booked_visit(conn, business["id"], person.id)
        later = parse_local(visit["starts_at"]) if visit else None
        reply = _silence_reply(person.name, slot, later)
        mode, delivered = _outbound(store, app, dialogue, business["name"], person, reply)
        _message(conn, dialogue["id"], "agent", reply)
        _event(
            conn,
            case_id,
            "agent",
            delivered,
            client_id=person.id,
            client_name=person.name,
            channel=dialogue["channel"],
            mode=mode,
        )
    conn.commit()
    return _case_payload(store, app, case_id)


def _take_slot(store: Store, app: FastAPI, appointment_id: str) -> dict:
    _use_clock(app)
    conn = store.conn
    appointment = conn.execute(
        "SELECT * FROM appointments WHERE id = ?", (appointment_id,)
    ).fetchone()
    if appointment is None:
        raise HTTPException(404, "Запись не найдена.")
    if appointment["role"] != "freed":
        raise HTTPException(400, "Снаружи можно занять только освобождённый слот.")
    if appointment["status"] == "taken":
        return {"appointment_id": appointment_id, "status": "taken"}
    if appointment["status"] != "cancelled":
        raise HTTPException(409, "Слот нельзя занять снаружи в этом состоянии.")
    updated = conn.execute(
        "UPDATE appointments SET status = 'taken' WHERE id = ? AND status = 'cancelled'",
        (appointment_id,),
    )
    if updated.rowcount == 1:
        case = conn.execute(
            "SELECT id FROM cases WHERE appointment_id = ?", (appointment_id,)
        ).fetchone()
        if case:
            _event(
                conn,
                case["id"],
                "slot_taken",
                "Слот занят вне «Раньше».",
                channel="yclients",
                mode="synthetic",
            )
    conn.commit()
    return {"appointment_id": appointment_id, "status": "taken"}


def _send_to_review(conn, app, case, person, dialogue, payment_id: str, reason: str) -> None:
    conn.execute(
        """
        UPDATE payments
        SET status = 'refused', confirmation_url = NULL
        WHERE id = ? AND status IN ('creating', 'failed', 'pending', 'refused')
        """,
        (payment_id,),
    )
    conn.execute(
        """
        UPDATE cases SET status = 'review'
        WHERE id = ? AND status = 'open' AND winner_client_id IS NULL
        """,
        (case["id"],),
    )
    _event(
        conn,
        case["id"],
        "review",
        reason,
        client_id=person.id,
        client_name=person.name,
        channel=dialogue["channel"] if dialogue else None,
        mode="refused",
    )
    conn.commit()


def _public_failure(app, error: BaseException) -> str:
    text = str(error)
    secret = str(app.state.env.get("YOOKASSA_MCP_TOKEN") or "")
    if secret and secret in text:
        text = text.replace(secret, "[redacted]")
    return review_reason(text)


def _review_reply(name: str) -> str:
    return (
        f"{name}, сейчас не могу выдать ссылку на оплату. "
        "Дело у администратора, это время не переношу. Ваша прежняя запись остаётся."
    )


def _silence_reply(name: str, slot: datetime, later: datetime | None) -> str:
    if later:
        return (
            f"{name}, мы не дождались ответа. Время {format_moment(slot)} больше не держим. "
            f"Ваша запись на {format_moment(later)} остаётся."
        )
    return (
        f"{name}, мы не дождались ответа. Время {format_moment(slot)} больше не держим. "
        "Ваша запись остаётся."
    )


def _slot_gone_text(name: str, slot: datetime, later: datetime | None) -> str:
    kept = f" Ваша запись на {format_moment(later)} без изменений." if later else ""
    return f"{name}, время {format_moment(slot)} уже занято.{kept}"


def _case_payload(store: Store, app: FastAPI, case_id: str) -> dict:
    _use_clock(app)
    conn = store.conn
    case = conn.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if case is None:
        raise HTTPException(404, "Дело не найдено.")
    business = conn.execute("SELECT * FROM businesses WHERE id = ?", (case["business_id"],)).fetchone()
    appointment = conn.execute(
        "SELECT * FROM appointments WHERE id = ?", (case["appointment_id"],)
    ).fetchone()
    service = conn.execute(
        "SELECT * FROM services WHERE business_id = ? AND id = ?",
        (business["id"], appointment["service_id"]),
    ).fetchone()
    rate = decimal_of(business["deposit_rate"])
    price = decimal_of(service["price"])
    amount = deposit_amount(price, rate)
    dialogues = conn.execute(
        """
        SELECT d.*, c.name AS client_name
        FROM dialogues d
        JOIN clients c ON c.business_id = ? AND c.id = d.client_id
        WHERE d.case_id = ?
        ORDER BY d.position
        """,
        (business["id"], case_id),
    ).fetchall()
    events = conn.execute(
        "SELECT * FROM events WHERE case_id = ? ORDER BY id", (case_id,)
    ).fetchall()
    exclusions = conn.execute(
        "SELECT name, reason FROM exclusions WHERE case_id = ? ORDER BY id", (case_id,)
    ).fetchall()
    payment = conn.execute("SELECT * FROM payments WHERE case_id = ?", (case_id,)).fetchone()
    winner_name = None
    if case["winner_client_id"]:
        winner = conn.execute(
            "SELECT name FROM clients WHERE business_id = ? AND id = ?",
            (business["id"], case["winner_client_id"]),
        ).fetchone()
        winner_name = winner["name"] if winner else None
    declined = {}
    for event in events:
        if event["kind"] != "client":
            continue
        if event["reply_intent"] == "decline":
            declined[event["client_id"]] = event["client_name"]
        elif event["reply_intent"] == "agree":
            declined.pop(event["client_id"], None)
    told = [event["client_name"] for event in events if event["kind"] == "slot_gone"]
    return {
        "case_id": case["id"],
        "status": case["status"],
        "business_id": business["id"],
        "business_name": business["name"],
        "kind": business["kind"],
        "schedule": "synthetic-yclients",
        "service": service["name"],
        "service_price": f"{money_string(price)} {service['currency']}",
        "deposit_rate": rate_label(rate),
        "amount": f"{money_string(amount)} {service['currency']}",
        "slot": appointment["starts_at"],
        "pool": [
            {"client_id": row["client_id"], "client_name": row["client_name"]} for row in dialogues
        ],
        "dialogues": [
            {
                "id": row["id"],
                "client_id": row["client_id"],
                "client_name": row["client_name"],
                "channel": row["channel"],
                "link": row["link"],
            }
            for row in dialogues
        ],
        "excluded": [{"name": row["name"], "reason": row["reason"]} for row in exclusions],
        "declined": list(declined.values()),
        "winner": winner_name,
        "payment_mode": payment["mode"] if payment else None,
        "paid": payment["status"] if payment else None,
        "link": payment["confirmation_url"] if payment else None,
        "payment_id": payment["id"] if payment else None,
        "refunds": [
            {
                "id": row["id"],
                "payment_id": row["payment_id"],
                "amount": row["amount"],
                "currency": row["currency"],
                "reason": row["reason"],
                "status": row["status"],
            }
            for row in conn.execute(
                "SELECT * FROM refund_cases WHERE case_id = ? ORDER BY created_at",
                (case_id,),
            ).fetchall()
        ],
        "pool_source": case["pool_source"] or "rule",
        "choices": [
            {
                "client_id": row["client_id"],
                "client_name": row["name"],
                "include": bool(row["include"]),
                "reason": row["reason"],
                "source": row["source"],
            }
            for row in conn.execute(
                "SELECT * FROM pool_choices WHERE case_id = ? ORDER BY id",
                (case_id,),
            ).fetchall()
        ],
        "told_slot_gone": told,
        "constraints": constraints_for_clients(
            conn,
            business["id"],
            [row["client_id"] for row in dialogues],
            _moment_now(),
        ),
        "events": [
            {
                "kind": event["kind"],
                "client_id": event["client_id"],
                "client_name": event["client_name"],
                "channel": event["channel"],
                "mode": event["mode"],
                "text": event["body"],
                "reply_intent": event["reply_intent"],
                "reply_source": event["reply_source"],
            }
            for event in events
        ],
    }


def _admin_html(store: Store, test_payments: bool) -> str:
    conn = store.conn
    cases = conn.execute(
        """
        SELECT c.id, c.status, c.business_id, b.name AS business_name, b.kind, c.winner_client_id
        FROM cases c
        JOIN businesses b ON b.id = c.business_id
        ORDER BY c.created_at
        """
    ).fetchall()
    freed = conn.execute(
        """
        SELECT a.id, b.name AS business_name, c.name AS client_name, a.starts_at, a.status
        FROM appointments a
        JOIN businesses b ON b.id = a.business_id
        JOIN clients c ON c.business_id = a.business_id AND c.id = a.client_id
        WHERE a.role = 'freed'
        ORDER BY a.rowid
        """
    ).fetchall()
    rows = []
    for case in cases:
        winner = "—"
        if case["winner_client_id"]:
            found = conn.execute(
                "SELECT name FROM clients WHERE business_id = ? AND id = ?",
                (case["business_id"], case["winner_client_id"]),
            ).fetchone()
            winner = found["name"] if found else case["winner_client_id"]
        rows.append(
            "<tr>"
            f"<td><a href=\"/admin/cases/{html.escape(case['id'])}\">{html.escape(case['id'])}</a></td>"
            f"<td>{html.escape(case['business_name'])}</td>"
            f"<td>{html.escape(_status_label(case['status']))}</td>"
            f"<td>{html.escape(winner)}</td>"
            "</tr>"
        )
    slots = []
    for appointment in freed:
        button = ""
        if appointment["status"] == "booked":
            button = (
                f"<form method=\"post\" action=\"/yclients/appointments/{html.escape(appointment['id'])}/cancel\">"
                "<button type=\"submit\">Отменить запись</button></form>"
            )
        slots.append(
            "<tr>"
            f"<td>{html.escape(appointment['business_name'])}</td>"
            f"<td>{html.escape(appointment['client_name'])}</td>"
            f"<td>{html.escape(appointment['starts_at'])}</td>"
            f"<td>{html.escape(appointment['status'])}</td>"
            f"<td>{button}</td>"
            "</tr>"
        )
    test_form = (
        '<form method="post" action="/admin/test-payment">'
        '<button type="submit">Начать тест оплаты</button></form>'
        if test_payments else ""
    )
    body = (
        f"<h1>Журнал дел</h1>{test_form}"
        "<p class=\"note\">Синтетический YCLIENTS. Отмена слота открывает дело и пишет всем из пула.</p>"
        "<h2>Слоты</h2>"
        "<table><tr><th>Бизнес</th><th>Клиент</th><th>Начало</th><th>Статус</th><th></th></tr>"
        + "".join(slots)
        + "</table>"
        "<h2>Дела</h2>"
        "<table><tr><th>Дело</th><th>Бизнес</th><th>Статус</th><th>Кто оплатил</th></tr>"
        + ("".join(rows) or "<tr><td colspan=\"4\">Пока пусто</td></tr>")
        + "</table>"
        + _refund_section(conn)
    )
    return _page("Журнал дел", '<p><a href="/studio">Открыть расписание студии</a></p>' + body)


def _refund_section(conn) -> str:
    rows = conn.execute(
        """
        SELECT r.payment_id, r.amount, r.currency, r.reason, r.status,
               b.name AS business_name, c.name AS client_name
        FROM refund_cases r
        JOIN businesses b ON b.id = r.business_id
        JOIN clients c ON c.business_id = r.business_id AND c.id = r.client_id
        ORDER BY r.created_at
        """
    ).fetchall()
    body = [
        "<h2>Случаи возврата</h2>",
        "<p class=\"note\">Возврат делает администратор в кабинете или по API. "
        "Через MCP возврат не создаётся.</p>",
    ]
    if not rows:
        body.append("<p>Пока нет</p>")
        return "".join(body)
    body.append("<table><tr><th>Платёж</th><th>Клиент</th><th>Сумма</th><th>Причина</th></tr>")
    for row in rows:
        body.append(
            "<tr>"
            f"<td>{html.escape(row['payment_id'])}</td>"
            f"<td>{html.escape(row['client_name'])}</td>"
            f"<td>{html.escape(row['amount'])} {html.escape(row['currency'])}</td>"
            f"<td>{html.escape(row['reason'])}</td>"
            "</tr>"
        )
    body.append("</table>")
    return "".join(body)


def _refund_lines(refunds: list) -> str:
    if not refunds:
        return ""
    items = "".join(
        f"<li>{html.escape(item['payment_id'])}: {html.escape(item['reason'])}</li>" for item in refunds
    )
    return "<h2>Случай возврата</h2><ul>" + items + "</ul>"


def _admin_case_html(store: Store, app: FastAPI, case_id: str) -> str:
    payload = _case_payload(store, app, case_id)
    events = []
    for event in payload["events"]:
        who = event["client_name"] or ""
        decision = ""
        if event["reply_source"] or event["reply_intent"]:
            source = event["reply_source"]
            if source == "local":
                source = "Локальные правила"
            label = " → ".join(filter(None, (source, event["reply_intent"])))
            decision = f'<br><small>{html.escape(label)}</small>'
        events.append(
            "<tr>"
            f"<td>{html.escape(event['kind'])}</td>"
            f"<td>{html.escape(who)}</td>"
            f"<td>{html.escape(event['channel'] or '')}</td>"
            f"<td>{html.escape(event['mode'] or '')}</td>"
            f"<td>{_esc(event['text'])}{decision}</td>"
            "</tr>"
        )
    chats = []
    for dialogue in payload["dialogues"]:
        chats.append(
            f"<li><a href=\"/chat/{html.escape(dialogue['id'])}\">{html.escape(dialogue['client_name'])}</a>"
            f" — {html.escape(dialogue['channel'])}</li>"
        )
    excluded = ", ".join(
        f"{html.escape(item['name'])} ({html.escape(item['reason'])})" for item in payload["excluded"]
    ) or "нет"
    source = payload.get("pool_source") or "rule"
    source_label = "правило 7 дней" if source == "rule" else source
    choice_items = "".join(
        "<li>"
        f"{html.escape(item['client_name'])} — "
        f"{'в пуле' if item['include'] else 'не в пуле'}, "
        f"{html.escape(item['reason'])}</li>"
        for item in payload.get("choices") or []
    )
    link = payload["link"] or "—"
    body = (
        f"<p><a href=\"/admin\">Журнал</a></p>"
        f"<h1>{html.escape(payload['business_name'])}</h1>"
        f"<p>Дело {html.escape(payload['case_id'])}. Статус: {html.escape(_status_label(payload['status']))}.</p>"
        f"<p>Услуга: {html.escape(payload['service'])}, {html.escape(payload['service_price'])}. "
        f"Аванс {html.escape(payload['deposit_rate'])}: {html.escape(payload['amount'])}.</p>"
        f"<p>Слот: {html.escape(payload['slot'])}.</p>"
        f"<p>Оплатил: {html.escape(payload['winner'] or '—')}. "
        f"Статус оплаты: {html.escape(payload['paid'] or '—')}.</p>"
        + (
            "<p>Оплата ещё не прошла. Слот не занят.</p>"
            if payload["paid"] == "pending"
            else ""
        )
        + _refund_lines(payload["refunds"])
        + f"<p>Ссылка на оплату: {html.escape(link)}</p>"
        f"<p>Пул собрал: {html.escape(source_label)}.</p>"
        f"<ul>{choice_items}</ul>"
        f"<p>Не вошли в пул: {excluded}.</p>"
        "<h2>Диалоги</h2><ul>"
        + "".join(chats)
        + "</ul>"
        "<h2>Журнал</h2>"
        "<table><tr><th>Событие</th><th>Клиент</th><th>Канал</th><th>Режим</th><th>Текст</th></tr>"
        + "".join(events)
        + "</table>"
    )
    return _page(payload["business_name"], body)


def _chat_html(store: Store, dialogue_id: str) -> str:
    conn = store.conn
    dialogue = conn.execute("SELECT * FROM dialogues WHERE id = ?", (dialogue_id,)).fetchone()
    if dialogue is None:
        raise HTTPException(404, "Диалог не найден.")
    case = conn.execute("SELECT * FROM cases WHERE id = ?", (dialogue["case_id"],)).fetchone()
    business = conn.execute("SELECT * FROM businesses WHERE id = ?", (case["business_id"],)).fetchone()
    client = conn.execute(
        "SELECT * FROM clients WHERE business_id = ? AND id = ?",
        (business["id"], dialogue["client_id"]),
    ).fetchone()
    messages = conn.execute(
        "SELECT role, body FROM messages WHERE dialogue_id = ? ORDER BY id",
        (dialogue_id,),
    ).fetchall()
    payment = conn.execute(
        "SELECT * FROM payments WHERE case_id = ? AND client_id = ?",
        (case["id"], client["id"]),
    ).fetchone()
    blocks = []
    for message in messages:
        role = "Администратор" if message["role"] == "agent" else client["name"]
        blocks.append(
            f"<div class=\"message\"><div class=\"role\">{html.escape(role)}</div>"
            f"<div>{_esc(message['body'])}</div></div>"
        )
    confirm = ""
    if payment and payment["status"] == "pending" and not case["winner_client_id"]:
        if payment["mode"] == "dry-run":
            confirm = (
                f"<form method=\"post\" action=\"/payments/{html.escape(payment['id'])}/confirm\">"
                "<button type=\"submit\">Подтвердить учебную оплату</button></form>"
                "<p class=\"note\">Кнопка только для учебного прогона. Страницу оплаты не открываем.</p>"
            )
        else:
            confirm = (
                f'<p><a href="{html.escape(payment["confirmation_url"])}" target="_blank" '
                'rel="noopener noreferrer">Перейти к оплате в ЮKassa</a></p>'
                f"<form method=\"post\" action=\"/payments/{html.escape(payment['id'])}/confirm\">"
                "<button type=\"submit\">Проверить оплату</button></form>"
                "<p class=\"note\">Пока оплата не прошла, слот не занимаем.</p>"
            )
    channel_note = (
        "Этот разговор идёт в веб-чате: в SMS или письме была ссылка сюда."
        if dialogue["channel"] != "telegram"
        else "У клиента есть Telegram. Здесь видна та же переписка."
    )
    studio_intro = ""
    if business["id"].startswith("payment-demo-studio-"):
        run_id = business["id"].removeprefix("payment-demo-studio-")
        visit = _booked_visit(conn, business["id"], client["id"])
        current = format_moment(parse_local(visit["starts_at"])) if visit else "—"
        studio_intro = (f'<link rel="stylesheet" href="/studio-assets/chat.css">'
                        f'<a href="/studio/{html.escape(run_id)}">← Расписание студии</a>'
                        f'<article>Ваша запись · Мужская стрижка<br>{html.escape(current)}</article>')
    body = (
        f"<p><a href=\"/admin/cases/{html.escape(case['id'])}\">Дело</a></p>"
        f"<h1>{html.escape(business['name'])}</h1>"
        f"<p>{html.escape(client['name'])}. {html.escape(channel_note)}</p>"
        + "".join(blocks)
        + "<form method=\"post\" action=\""
        + html.escape(f"/chat/{dialogue_id}/messages")
        + "\">"
        + "<label>Сообщение<br><input type=\"text\" name=\"text\" required></label><br>"
        + "<button type=\"submit\">Отправить</button></form>"
        + confirm
    )
    return _page(client["name"], studio_intro + body)
