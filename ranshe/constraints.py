"""Client windows stated in chat. Payment and the pool do not read this module to decide.

Rows live in chat_constraints. If a later client-facts table is present, active
rows are read from it as well and this module does not change that table.
"""

import json
import re
import sqlite3
from datetime import datetime, timedelta

from ranshe.clock import moment_iso
from ranshe.errors import PrecheckError

CONSTRAINT_TTL = timedelta(days=30)
KINDS = frozenset({"time_window", "weekdays", "no_earlier", "note"})
NOTE_MAX = 160
_CLOCK = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
_LINK = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_FACT_TABLES = ("chat_constraints", "client_constraints", "client_facts")
_KIND_FIELDS = {
    "not_before": ("not_before", "time_from", "earliest"),
    "not_after": ("not_after", "time_to", "latest"),
    "weekdays": ("weekdays", "days"),
    "note": ("note", "comment", "rule"),
    "expires_at": ("expires_at", "valid_until", "expires_on"),
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS chat_constraints (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    business_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    not_before TEXT,
    not_after TEXT,
    weekdays TEXT,
    note TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chat_constraints_client
    ON chat_constraints (business_id, client_id);
"""


def normalize_constraint(arguments) -> dict | None:
    """Return stored fields, or None when the call is not a constraint."""

    if not isinstance(arguments, dict):
        return None
    kind = arguments.get("kind")
    if kind not in KINDS:
        return None
    not_before = _clock(arguments.get("not_before"))
    not_after = _clock(arguments.get("not_after"))
    if arguments.get("not_before") not in (None, "") and not_before is None:
        return None
    if arguments.get("not_after") not in (None, "") and not_after is None:
        return None
    weekdays = _weekdays(arguments.get("weekdays"))
    if "weekdays" in arguments and arguments.get("weekdays") not in (None, []) and weekdays is None:
        return None
    note = _note(arguments.get("note"))
    if kind == "time_window" and not (not_before or not_after):
        return None
    if kind == "weekdays" and not weekdays:
        return None
    if kind == "no_earlier" and not not_before:
        return None
    if kind == "note" and not note:
        return None
    stored = {"kind": kind}
    if not_before:
        stored["not_before"] = not_before
    if not_after:
        stored["not_after"] = not_after
    if weekdays:
        stored["weekdays"] = weekdays
    if note:
        stored["note"] = note
    return stored


def save_constraint(conn: sqlite3.Connection, business_id: str, client_id: str, fields: dict, now: datetime) -> dict:
    """Insert one validated window. The caller keeps the current offer as it is."""

    created_at = moment_iso(now)
    expires_at = moment_iso(now + CONSTRAINT_TTL)
    weekdays = fields.get("weekdays") or []
    conn.execute(
        """
        INSERT INTO chat_constraints (
            business_id, client_id, kind, not_before, not_after, weekdays, note, created_at, expires_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            business_id,
            client_id,
            fields["kind"],
            fields.get("not_before"),
            fields.get("not_after"),
            json.dumps(weekdays, ensure_ascii=False) if weekdays else None,
            fields.get("note"),
            created_at,
            expires_at,
        ),
    )
    return {**fields, "client_id": client_id, "expires_at": expires_at}


def load_constraints(conn: sqlite3.Connection, business_id: str, client_id: str, now: datetime) -> list[dict]:
    """Active windows for one client, chat rows and any client-facts rows included."""

    found = load_chat_constraints(conn, business_id, client_id, now)
    for table in _FACT_TABLES:
        if table == "chat_constraints":
            continue
        found.extend(_read_table(conn, table, business_id, client_id, now))
    found.extend(_read_client_columns(conn, business_id, client_id, now))
    return found


def constraints_for_clients(
    conn: sqlite3.Connection, business_id: str, client_ids: list[str], now: datetime
) -> list[dict]:
    rows: list[dict] = []
    seen: set[str] = set()
    for client_id in client_ids:
        if client_id in seen:
            continue
        seen.add(client_id)
        rows.extend(load_constraints(conn, business_id, client_id, now))
    return rows


def _parse_expiry(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise PrecheckError(f"Срок без часового пояса: {value}")
    return parsed


def _clock(value) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        return None
    match = _CLOCK.fullmatch(value.strip())
    if not match:
        return None
    return f"{int(match.group(1)):02d}:{match.group(2)}"


def _weekdays(value) -> list[int] | None:
    if value is None:
        return []
    if not isinstance(value, list):
        return None
    days: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int):
            return None
        if item < 0 or item > 6 or item in days:
            return None
        days.append(item)
    return days


def _note(value) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        return None
    text = _LINK.sub("", value)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return None
    return text[:NOTE_MAX]


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", table):
        return set()
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if exists is None:
        return set()
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _pick(columns: set[str], names: tuple[str, ...]) -> str | None:
    for name in names:
        if name in columns:
            return name
    return None


def _read_table(conn, table: str, business_id: str, client_id: str, now: datetime) -> list[dict]:
    columns = _columns(conn, table)
    if "client_id" not in columns or "business_id" not in columns:
        return []
    if "kind" not in columns and _pick(columns, _KIND_FIELDS["not_before"]) is None:
        return []
    rows = conn.execute(
        f"SELECT * FROM {table} WHERE business_id = ? AND client_id = ? ORDER BY rowid",
        (business_id, client_id),
    ).fetchall()
    return [item for item in (_row_constraint(row, columns, client_id, now) for row in rows) if item]


def _read_client_columns(conn, business_id: str, client_id: str, now: datetime) -> list[dict]:
    columns = _columns(conn, "clients")
    names = [name for group in _KIND_FIELDS.values() for name in group]
    if not columns.intersection(names):
        return []
    row = conn.execute(
        "SELECT * FROM clients WHERE business_id = ? AND id = ?",
        (business_id, client_id),
    ).fetchone()
    if row is None:
        return []
    item = _row_constraint(row, columns, client_id, now)
    return [item] if item else []


def _row_constraint(row, columns: set[str], client_id: str, now: datetime) -> dict | None:
    expires_name = _pick(columns, _KIND_FIELDS["expires_at"])
    if expires_name and row[expires_name]:
        try:
            if _parse_expiry(str(row[expires_name])) <= now:
                return None
        except (ValueError, PrecheckError):
            return None
    kind = row["kind"] if "kind" in columns and row["kind"] in KINDS else None
    not_before = _field_clock(row, columns, "not_before")
    not_after = _field_clock(row, columns, "not_after")
    weekdays = _field_weekdays(row, columns)
    note = _field_note(row, columns)
    if kind is None:
        if not_before or not_after:
            kind = "time_window"
        elif weekdays:
            kind = "weekdays"
        elif note:
            kind = "note"
        else:
            return None
    item = {"client_id": client_id, "kind": kind}
    if not_before:
        item["not_before"] = not_before
    if not_after:
        item["not_after"] = not_after
    if weekdays:
        item["weekdays"] = weekdays
    if note:
        item["note"] = note
    if expires_name and row[expires_name]:
        item["expires_at"] = str(row[expires_name])
    return item


def _field_clock(row, columns: set[str], key: str) -> str | None:
    name = _pick(columns, _KIND_FIELDS[key])
    if not name or row[name] in (None, ""):
        return None
    return _clock(str(row[name]))


def _field_weekdays(row, columns: set[str]) -> list[int]:
    name = _pick(columns, _KIND_FIELDS["weekdays"])
    if not name or row[name] in (None, ""):
        return []
    raw = row[name]
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return []
    parsed = _weekdays(raw)
    return parsed or []


def _field_note(row, columns: set[str]) -> str | None:
    name = _pick(columns, _KIND_FIELDS["note"])
    if not name:
        return None
    return _note(row[name] if isinstance(row[name], str) else None)


def load_chat_constraints(conn: sqlite3.Connection, business_id: str, client_id: str, now: datetime) -> list[dict]:
    columns = _columns(conn, "chat_constraints")
    if not columns:
        return []
    rows = conn.execute(
        """
        SELECT * FROM chat_constraints
        WHERE business_id = ? AND client_id = ?
        ORDER BY id
        """,
        (business_id, client_id),
    ).fetchall()
    return [item for item in (_row_constraint(row, columns, client_id, now) for row in rows) if item]
