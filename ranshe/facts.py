"""Client facts the pool can read. The chat does not interpret them.

A fact is a time window, a short preference, a past reply token, whether the
current visit is already prepaid, and how far that visit sits from the freed
slot. Distance is computed from the two start times. It is not a street address.
"""

from datetime import datetime

from ranshe.clock import MOSCOW, moment_iso
from ranshe.db import parse_local

FACT_CODES = ("time_not_before", "time_not_after", "preference", "past_reply")
PAST_REPLIES = {"", "declined_early_hour", "accepted_earlier", "asked_for_earlier"}


def distance_fields(slot: datetime, starts: datetime) -> dict:
    slot = slot.astimezone(MOSCOW).replace(microsecond=0)
    starts = starts.astimezone(MOSCOW).replace(microsecond=0)
    return {
        "days_earlier": (starts.date() - slot.date()).days,
        "hours_earlier": int((starts - slot).total_seconds() // 3600),
        "same_clock_hour": (starts.hour, starts.minute) == (slot.hour, slot.minute),
    }


def fields_from_custom(custom_fields) -> dict:
    found = {code: "" for code in FACT_CODES}
    if not isinstance(custom_fields, list):
        return found
    for item in custom_fields:
        if not isinstance(item, dict):
            continue
        code = item.get("code")
        if code not in FACT_CODES:
            continue
        value = item.get("value")
        found[code] = value.strip() if isinstance(value, str) else ""
    return found


def pack_visit(
    *,
    visit_id: str,
    client_id: str,
    service_id: str,
    starts_at: str,
    name: str,
    has_telegram,
    phone,
    email,
    prepaid,
    time_not_before,
    time_not_after,
    preference,
    past_reply,
    slot: datetime,
) -> dict:
    starts = parse_local(starts_at)
    window_before = _blank(time_not_before)
    window_after = _blank(time_not_after)
    packed = {
        "visit_id": visit_id,
        "client_id": client_id,
        "service_id": service_id,
        "starts_at": moment_iso(starts),
        "name": name,
        "has_telegram": bool(has_telegram),
        "phone": phone,
        "email": email,
        "prepaid": bool(prepaid),
        "time_not_before": window_before,
        "time_not_after": window_after,
        "preference": _blank(preference) or "",
        "past_reply": _blank(past_reply) or "",
    }
    packed.update(distance_fields(slot, starts))
    return packed


def load_local_visits(conn, business_id: str, appointment_id: str, slot: datetime) -> list[dict]:
    rows = conn.execute(
        """
        SELECT a.id AS visit_id, a.client_id, a.service_id, a.starts_at, a.prepaid,
               c.name, c.has_telegram, c.phone, c.email,
               f.time_not_before, f.time_not_after, f.preference, f.past_reply
        FROM appointments a
        JOIN clients c ON c.business_id = a.business_id AND c.id = a.client_id
        LEFT JOIN client_facts f ON f.business_id = a.business_id AND f.client_id = a.client_id
        WHERE a.business_id = ? AND a.status = 'booked' AND a.id != ?
        ORDER BY a.starts_at, a.client_id
        """,
        (business_id, appointment_id),
    ).fetchall()
    return [
        pack_visit(
            visit_id=row["visit_id"],
            client_id=row["client_id"],
            service_id=row["service_id"],
            starts_at=row["starts_at"],
            name=row["name"],
            has_telegram=row["has_telegram"],
            phone=row["phone"],
            email=row["email"],
            prepaid=row["prepaid"],
            time_not_before=row["time_not_before"],
            time_not_after=row["time_not_after"],
            preference=row["preference"],
            past_reply=row["past_reply"],
            slot=slot,
        )
        for row in rows
    ]


def comment_of(time_not_before: str | None, time_not_after: str | None, preference: str) -> str:
    parts = []
    if preference:
        parts.append(preference)
    if time_not_before or time_not_after:
        parts.append(f"окно {time_not_before or '00:00'}-{time_not_after or '23:59'}")
    return ", ".join(parts)


def _blank(value) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
