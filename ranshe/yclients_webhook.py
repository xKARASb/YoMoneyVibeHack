"""YCLIENTS record webhook. No live account: nothing here calls the YCLIENTS API.

The body is the record event from YCLIENTS: company_id, resource "record",
resource_id, status create/update/delete, and data. Each delivery is stored
under one key. The same delivery again is acknowledged and does not open
another case.

A cancellation re-reads the appointment in the local synthetic schedule and
starts the same case as POST /yclients/appointments/{id}/cancel. The external
id YCLIENTS puts in data.api_id is the appointment id in that schedule.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime

from fastapi import FastAPI, HTTPException, Request

from ranshe.clock import MOSCOW, moment_iso
from ranshe.db import Store

WEBHOOK_PATH = "/yclients/webhook"

_STATUSES = {"create", "update", "delete"}
_HIDDEN = {"phone", "email", "card", "sms_now_text"}
_CHANGED_AT = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:?[0-9]{2})?$"
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS yclients_webhook_events (
    event_key TEXT PRIMARY KEY,
    company_id TEXT NOT NULL,
    resource TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    status TEXT NOT NULL,
    appointment_id TEXT,
    slot_status TEXT,
    starts_at TEXT,
    case_id TEXT,
    payload TEXT NOT NULL,
    received_at TEXT NOT NULL
);
"""


@dataclass(frozen=True)
class RecordEvent:
    company_id: int
    resource_id: int
    status: str
    data: dict


def register_yclients_webhook(app: FastAPI, store: Store) -> None:
    """Attach the record webhook. The caller keeps using the same app store."""

    @app.post(WEBHOOK_PATH)
    async def yclients_record_webhook(request: Request):
        try:
            body = await request.json()
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise HTTPException(400, "Тело вебхука должно быть JSON.") from None
        with store.lock:
            return accept_record_webhook(store, app, body, str(request.base_url))


def accept_record_webhook(store: Store, app: FastAPI, body, base_url: str) -> dict:
    """Store one record event, re-read the slot, and start a case on cancellation.

    The caller holds store.lock. A repeated event key returns the first result
    and does not write again.
    """

    event = parse_record_webhook(body)
    conn = store.conn
    conn.execute(_SCHEMA)
    key = _event_key(event, body)
    existing = conn.execute(
        "SELECT * FROM yclients_webhook_events WHERE event_key = ?",
        (key,),
    ).fetchone()
    if existing is not None:
        return _ack(existing, duplicate=True, case_started=False)

    appointment = _reread_slot(conn, event)
    case_id = None
    case_started = False
    if appointment is not None and _is_cancellation(event):
        if appointment["role"] == "freed" and appointment["status"] == "booked":
            opened = _start_freed_case(store, app, appointment["id"], base_url)
            case_id = opened["case_id"]
            case_started = True
            appointment = conn.execute(
                "SELECT * FROM appointments WHERE id = ?",
                (appointment["id"],),
            ).fetchone()
        elif appointment["status"] == "cancelled":
            found = conn.execute(
                """
                SELECT id FROM cases
                WHERE appointment_id = ?
                ORDER BY created_at
                LIMIT 1
                """,
                (appointment["id"],),
            ).fetchone()
            case_id = found["id"] if found else None

    received_at = moment_iso(datetime.now(MOSCOW))
    conn.execute(
        """
        INSERT INTO yclients_webhook_events (
            event_key, company_id, resource, resource_id, status,
            appointment_id, slot_status, starts_at, case_id, payload, received_at
        ) VALUES (?, ?, 'record', ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            key,
            str(event.company_id),
            str(event.resource_id),
            event.status,
            appointment["id"] if appointment is not None else None,
            appointment["status"] if appointment is not None else None,
            appointment["starts_at"] if appointment is not None else None,
            case_id,
            json.dumps(_redact(body), ensure_ascii=False, sort_keys=True),
            received_at,
        ),
    )
    conn.commit()
    row = conn.execute(
        "SELECT * FROM yclients_webhook_events WHERE event_key = ?",
        (key,),
    ).fetchone()
    return _ack(row, duplicate=False, case_started=case_started)


def parse_record_webhook(body) -> RecordEvent:
    """Require the YCLIENTS record envelope. Other resources are rejected."""

    if not isinstance(body, dict):
        raise HTTPException(400, "Тело вебхука должно быть объектом JSON.")
    missing = [
        name
        for name in ("company_id", "resource", "resource_id", "status", "data")
        if name not in body
    ]
    if missing:
        raise HTTPException(400, "В вебхуке записи нет полей: " + ", ".join(missing) + ".")
    company_id = body["company_id"]
    resource_id = body["resource_id"]
    status = body["status"]
    data = body["data"]
    if body["resource"] != "record":
        raise HTTPException(400, "Этот адаптер принимает вебхук записи: resource равен record.")
    if type(company_id) is not int or company_id <= 0:
        raise HTTPException(400, "Поле company_id должно быть целым числом филиала.")
    if type(resource_id) is not int or resource_id <= 0:
        raise HTTPException(400, "Поле resource_id должно быть целым числом записи.")
    if status not in _STATUSES:
        raise HTTPException(400, "Поле status должно быть create, update или delete.")
    if not isinstance(data, dict):
        raise HTTPException(400, "Поле data должно быть объектом записи.")
    record_id = data.get("id")
    if record_id is not None and record_id != resource_id:
        raise HTTPException(400, "data.id не совпадает с resource_id.")
    return RecordEvent(
        company_id=company_id,
        resource_id=resource_id,
        status=status,
        data=data,
    )


def _is_cancellation(event: RecordEvent) -> bool:
    """Delete, an explicit deleted flag, or attendance -1 frees the slot."""

    if event.status == "delete":
        return True
    if event.data.get("deleted") is True:
        return True
    return event.data.get("attendance") == -1


def _event_key(event: RecordEvent, body: dict) -> str:
    """One key per record version. A repeat of that version is the same key."""

    changed = event.data.get("last_change_date")
    if isinstance(changed, str) and _CHANGED_AT.fullmatch(changed):
        version = changed
    else:
        canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        version = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    return f"record:{event.company_id}:{event.resource_id}:{event.status}:{version}"


def _reread_slot(conn, event: RecordEvent):
    """Read the appointment from SQLite. The webhook body is not the schedule."""

    candidates: list[str] = []
    api_id = event.data.get("api_id")
    if isinstance(api_id, str) and api_id.strip() and "\n" not in api_id:
        candidates.append(api_id.strip())
    candidates.append(str(event.resource_id))
    seen: set[str] = set()
    for appointment_id in candidates:
        if appointment_id in seen:
            continue
        seen.add(appointment_id)
        row = conn.execute(
            "SELECT * FROM appointments WHERE id = ?",
            (appointment_id,),
        ).fetchone()
        if row is not None:
            return row
    return None


def _start_freed_case(store: Store, app: FastAPI, appointment_id: str, base_url: str) -> dict:
    """Open the case the synthetic cancel already opens. Do not change that path."""

    from ranshe.app import _cancel

    return _cancel(store, app, appointment_id, base_url)


def _redact(value):
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items() if key not in _HIDDEN}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def _ack(row, *, duplicate: bool, case_started: bool) -> dict:
    slot = None
    if row["appointment_id"] is not None:
        slot = {
            "appointment_id": row["appointment_id"],
            "status": row["slot_status"],
            "starts_at": row["starts_at"],
        }
    return {
        "accepted": True,
        "duplicate": duplicate,
        "event_key": row["event_key"],
        "company_id": int(row["company_id"]),
        "resource": "record",
        "resource_id": int(row["resource_id"]),
        "status": row["status"],
        "slot": slot,
        "case_id": row["case_id"],
        "case_started": case_started,
    }
