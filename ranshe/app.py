"""FastAPI app: synthetic YCLIENTS in SQLite, web chat, payment callback, case journal."""

import html
import os
import uuid
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ranshe.channels import DeliveryLog, channel_for
from ranshe.clock import MOSCOW, format_moment, moment_iso
from ranshe.db import Store, decimal_of, parse_local, seed
from ranshe.errors import PrecheckError
from ranshe.interpret import build_reader
from ranshe.models import Person
from ranshe.money import deposit_amount, money_string, rate_label
from ranshe.schedule import default_fixture_path, load_businesses
from ranshe.story import LATER_THAN, invite_text
from ranshe.yclients_webhook import register_yclients_webhook
from ranshe.yookassa import build_payments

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
) -> FastAPI:
    fixture = Path(fixture_path or default_fixture_path())
    settings = env if env is not None else os.environ
    businesses = load_businesses(fixture, now=now)
    store = Store(db_path)
    seed(store.conn, businesses)
    app = FastAPI(title="Раньше")
    app.state.store = store
    app.state.env = settings
    app.state.gateway = build_payments(settings)
    app.state.reader = build_reader(settings)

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
            payload = _client_message(store, app, dialogue_id, text)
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

    @app.get("/cases/{case_id}")
    def case_json(case_id: str):
        with store.lock:
            return _case_payload(store, app, case_id)

    @app.get("/admin", response_class=HTMLResponse)
    def admin():
        with store.lock:
            page = _admin_html(store)
        return HTMLResponse(page)

    @app.get("/admin/cases/{case_id}", response_class=HTMLResponse)
    def admin_case(case_id: str):
        with store.lock:
            page = _admin_case_html(store, app, case_id)
        return HTMLResponse(page)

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


def _now() -> str:
    return moment_iso(datetime.now(MOSCOW))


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
    conn.execute(
        """
        INSERT INTO events (case_id, kind, client_id, client_name, channel, mode, body, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (case_id, kind, client_id, client_name, channel, mode, body, _now()),
    )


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
    horizon = slot + LATER_THAN
    visits = conn.execute(
        """
        SELECT a.client_id, a.service_id, a.starts_at,
               c.name, c.has_telegram, c.phone, c.email
        FROM appointments a
        JOIN clients c ON c.business_id = a.business_id AND c.id = a.client_id
        WHERE a.business_id = ? AND a.status = 'booked' AND a.id != ?
        ORDER BY a.starts_at, a.client_id
        """,
        (business["id"], appointment_id),
    ).fetchall()
    pool = []
    excluded = []
    seen: set[str] = set()
    for visit in visits:
        if visit["client_id"] in seen:
            continue
        if visit["service_id"] != appointment["service_id"]:
            excluded.append((visit["name"], "другая услуга"))
            seen.add(visit["client_id"])
            continue
        if visit["client_id"] == appointment["client_id"]:
            excluded.append((visit["name"], "клиент отменённой записи"))
            seen.add(visit["client_id"])
            continue
        if parse_local(visit["starts_at"]) < horizon:
            excluded.append((visit["name"], "запись ближе семи дней"))
            seen.add(visit["client_id"])
            continue
        seen.add(visit["client_id"])
        pool.append(visit)
    if len(pool) < 3:
        raise PrecheckError("В пуле должно быть несколько клиентов на один слот.")
    case_id = "case-" + uuid.uuid4().hex[:12]
    conn.execute(
        "UPDATE appointments SET status = 'cancelled' WHERE id = ?",
        (appointment_id,),
    )
    conn.execute(
        """
        INSERT INTO cases (id, business_id, appointment_id, status, winner_client_id, created_at)
        VALUES (?, ?, ?, 'open', NULL, ?)
        """,
        (case_id, business["id"], appointment_id, _now()),
    )
    for name, reason in excluded:
        conn.execute(
            "INSERT INTO exclusions (case_id, name, reason) VALUES (?, ?, ?)",
            (case_id, name, reason),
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


def _client_message(store: Store, app: FastAPI, dialogue_id: str, text: str) -> dict:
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
    _event(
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
    else:
        intent = app.state.reader.interpret(text)
        if intent == "decline":
            when = format_moment(later) if later else "вашу запись"
            reply = f"Хорошо, {person.name}. Запись на {when} остаётся."
        elif intent == "agree":
            payment_id, confirmation_url, reply = _agree(
                store, app, case, business, service, appointment, person, dialogue, slot
            )
        else:
            conn.commit()
            raise PrecheckError(f"Ответ {person.name} не разобран. Платёж не создаётся.")
    mode, delivered = _outbound(store, app, dialogue, business["name"], person, reply)
    _message(conn, dialogue_id, "agent", reply)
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
    return {
        "dialogue_id": dialogue_id,
        "intent": intent,
        "reply": reply,
        "payment_id": payment_id,
        "confirmation_url": confirmation_url,
    }


def _agree(store, app, case, business, service, appointment, person, dialogue, slot) -> tuple[str | None, str | None, str]:
    conn = store.conn
    existing = conn.execute("SELECT * FROM payments WHERE case_id = ?", (case["id"],)).fetchone()
    rate = decimal_of(business["deposit_rate"])
    price = decimal_of(service["price"])
    amount = deposit_amount(price, rate)
    if existing and existing["status"] in {"creating", "pending", "demo-paid", "succeeded"}:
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
    except Exception:
        conn.execute("UPDATE payments SET status = 'failed' WHERE id = ?", (local_id,))
        conn.commit()
        raise
    if created.amount != amount:
        conn.execute("UPDATE payments SET status = 'failed' WHERE id = ?", (local_id,))
        conn.commit()
        raise PrecheckError("Сумма платежа не совпала с авансом бизнеса. Ссылка не отправляется.")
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
        f"{name}, фиксирую {format_moment(slot)}. "
        f"Аванс {rate_label(rate)} — {money_string(amount)} ₽.\n"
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
    conn = store.conn
    payment = conn.execute("SELECT * FROM payments WHERE id = ?", (payment_id,)).fetchone()
    if payment is None:
        raise HTTPException(404, "Платёж не найден.")
    case = conn.execute("SELECT * FROM cases WHERE id = ?", (payment["case_id"],)).fetchone()
    if case["winner_client_id"] == payment["client_id"]:
        return _case_payload(store, app, case["id"])
    if case["winner_client_id"]:
        raise HTTPException(409, "Время уже занято другим клиентом.")
    if payment["status"] not in {"pending", "demo-paid", "succeeded"}:
        raise HTTPException(409, "Платёж ещё нельзя подтвердить.")
    business = conn.execute("SELECT * FROM businesses WHERE id = ?", (case["business_id"],)).fetchone()
    appointment = conn.execute(
        "SELECT * FROM appointments WHERE id = ?", (case["appointment_id"],)
    ).fetchone()
    client = conn.execute(
        "SELECT * FROM clients WHERE business_id = ? AND id = ?",
        (business["id"], payment["client_id"]),
    ).fetchone()
    person = _person_of(client)
    expected = decimal_of(payment["amount"])
    if payment["mode"] == "dry-run":
        paid_status = "demo-paid"
        note = "Учебный прогон: оплату засчитали первой, денег через ЮKassa не списывали."
    else:
        remote = app.state.gateway.get_payment(payment["external_id"] or "")
        if remote.amount != expected:
            raise PrecheckError("Сумма при сверке не совпала с авансом. Слот не занят.")
        if remote.status != "succeeded":
            raise HTTPException(409, "ЮKassa ещё не подтвердила оплату. Слот не занят.")
        paid_status = "succeeded"
        note = "Оплата сверена через get_payment."
    conn.execute("UPDATE payments SET status = ? WHERE id = ?", (paid_status, payment_id))
    conn.execute(
        "UPDATE cases SET status = 'won', winner_client_id = ? WHERE id = ?",
        (person.id, case["id"]),
    )
    slot = parse_local(appointment["starts_at"])
    dialogue = conn.execute(
        "SELECT * FROM dialogues WHERE case_id = ? AND client_id = ?",
        (case["id"], person.id),
    ).fetchone()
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
        mode=paid_status,
    )
    others = conn.execute(
        "SELECT * FROM dialogues WHERE case_id = ? AND client_id != ? ORDER BY position",
        (case["id"], person.id),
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
    conn.commit()
    return _case_payload(store, app, case["id"])


def _slot_gone_text(name: str, slot: datetime, later: datetime | None) -> str:
    kept = f" Ваша запись на {format_moment(later)} без изменений." if later else ""
    return f"{name}, время {format_moment(slot)} уже занято.{kept}"


def _case_payload(store: Store, app: FastAPI, case_id: str) -> dict:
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
    declined = []
    for event in events:
        if event["kind"] == "client" and app.state.reader.interpret(event["body"]) == "decline":
            declined.append(event["client_name"])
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
        "declined": declined,
        "winner": winner_name,
        "payment_mode": payment["mode"] if payment else None,
        "paid": payment["status"] if payment else None,
        "link": payment["confirmation_url"] if payment else None,
        "payment_id": payment["id"] if payment else None,
        "told_slot_gone": told,
        "events": [
            {
                "kind": event["kind"],
                "client_id": event["client_id"],
                "client_name": event["client_name"],
                "channel": event["channel"],
                "mode": event["mode"],
                "text": event["body"],
            }
            for event in events
        ],
    }


def _admin_html(store: Store) -> str:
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
            f"<td>{html.escape(case['status'])}</td>"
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
    body = (
        "<h1>Журнал дел</h1>"
        "<p class=\"note\">Синтетический YCLIENTS. Отмена слота открывает дело и пишет всем из пула.</p>"
        "<h2>Слоты</h2>"
        "<table><tr><th>Бизнес</th><th>Клиент</th><th>Начало</th><th>Статус</th><th></th></tr>"
        + "".join(slots)
        + "</table>"
        "<h2>Дела</h2>"
        "<table><tr><th>Дело</th><th>Бизнес</th><th>Статус</th><th>Кто оплатил</th></tr>"
        + ("".join(rows) or "<tr><td colspan=\"4\">Пока пусто</td></tr>")
        + "</table>"
    )
    return _page("Журнал дел", body)


def _admin_case_html(store: Store, app: FastAPI, case_id: str) -> str:
    payload = _case_payload(store, app, case_id)
    events = []
    for event in payload["events"]:
        who = event["client_name"] or ""
        events.append(
            "<tr>"
            f"<td>{html.escape(event['kind'])}</td>"
            f"<td>{html.escape(who)}</td>"
            f"<td>{html.escape(event['channel'] or '')}</td>"
            f"<td>{html.escape(event['mode'] or '')}</td>"
            f"<td>{_esc(event['text'])}</td>"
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
    link = payload["link"] or "—"
    body = (
        f"<p><a href=\"/admin\">Журнал</a></p>"
        f"<h1>{html.escape(payload['business_name'])}</h1>"
        f"<p>Дело {html.escape(payload['case_id'])}. Статус: {html.escape(payload['status'])}.</p>"
        f"<p>Услуга: {html.escape(payload['service'])}, {html.escape(payload['service_price'])}. "
        f"Аванс {html.escape(payload['deposit_rate'])}: {html.escape(payload['amount'])}.</p>"
        f"<p>Слот: {html.escape(payload['slot'])}.</p>"
        f"<p>Оплатил: {html.escape(payload['winner'] or '—')}. "
        f"Статус оплаты: {html.escape(payload['paid'] or '—')}.</p>"
        f"<p>Ссылка на оплату: {html.escape(link)}</p>"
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
        confirm = (
            f"<form method=\"post\" action=\"/payments/{html.escape(payment['id'])}/confirm\">"
            "<button type=\"submit\">Подтвердить учебную оплату</button></form>"
            "<p class=\"note\">Кнопка только для учебного прогона. Страницу оплаты не открываем.</p>"
        )
    channel_note = (
        "Этот разговор идёт в веб-чате: в SMS или письме была ссылка сюда."
        if dialogue["channel"] != "telegram"
        else "У клиента есть Telegram. Здесь видна та же переписка."
    )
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
    return _page(client["name"], body)
