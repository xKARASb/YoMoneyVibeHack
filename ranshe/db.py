"""SQLite storage for the synthetic schedule, dialogues, payments, and the case journal."""

import sqlite3
import threading
from datetime import datetime
from decimal import Decimal

from ranshe.clock import moment_iso
from ranshe.constraints import SCHEMA as CONSTRAINT_SCHEMA
from ranshe.guards import SCHEMA as GUARD_SCHEMA
from ranshe.models import Business

SCHEMA = """
CREATE TABLE IF NOT EXISTS businesses (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    name TEXT NOT NULL,
    city TEXT NOT NULL,
    deposit_rate TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS services (
    business_id TEXT NOT NULL,
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    price TEXT NOT NULL,
    currency TEXT NOT NULL,
    duration_minutes INTEGER NOT NULL,
    PRIMARY KEY (business_id, id)
);
CREATE TABLE IF NOT EXISTS clients (
    business_id TEXT NOT NULL,
    id TEXT NOT NULL,
    name TEXT NOT NULL,
    has_telegram INTEGER NOT NULL,
    phone TEXT,
    email TEXT,
    PRIMARY KEY (business_id, id)
);
CREATE TABLE IF NOT EXISTS client_facts (
    business_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    time_not_before TEXT,
    time_not_after TEXT,
    preference TEXT NOT NULL DEFAULT '',
    past_reply TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (business_id, client_id)
);
CREATE TABLE IF NOT EXISTS appointments (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    service_id TEXT NOT NULL,
    specialist TEXT NOT NULL DEFAULT '',
    starts_at TEXT NOT NULL,
    status TEXT NOT NULL,
    role TEXT NOT NULL,
    prepaid INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    business_id TEXT NOT NULL,
    appointment_id TEXT NOT NULL,
    status TEXT NOT NULL,
    winner_client_id TEXT,
    created_at TEXT NOT NULL,
    offer_expires_at TEXT,
    pool_source TEXT
);
CREATE TABLE IF NOT EXISTS pool_choices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    name TEXT NOT NULL,
    include INTEGER NOT NULL,
    reason TEXT NOT NULL,
    source TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS exclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    name TEXT NOT NULL,
    reason TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dialogues (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    link TEXT,
    position INTEGER NOT NULL,
    link_sent INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dialogue_id TEXT NOT NULL,
    role TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    client_id TEXT,
    client_name TEXT,
    channel TEXT,
    mode TEXT,
    reply_intent TEXT,
    reply_source TEXT,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL UNIQUE,
    client_id TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    mode TEXT NOT NULL,
    external_id TEXT,
    confirmation_url TEXT,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS refund_cases (
    id TEXT PRIMARY KEY,
    case_id TEXT NOT NULL,
    payment_id TEXT NOT NULL UNIQUE,
    business_id TEXT NOT NULL,
    client_id TEXT NOT NULL,
    amount TEXT NOT NULL,
    currency TEXT NOT NULL,
    reason TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.executescript(CONSTRAINT_SCHEMA)
    conn.executescript(GUARD_SCHEMA)
    case_columns = {row[1] for row in conn.execute("PRAGMA table_info(cases)")}
    if "offer_expires_at" not in case_columns:
        conn.execute("ALTER TABLE cases ADD COLUMN offer_expires_at TEXT")
    if "pool_source" not in case_columns:
        conn.execute("ALTER TABLE cases ADD COLUMN pool_source TEXT")
    appointment_columns = {row[1] for row in conn.execute("PRAGMA table_info(appointments)")}
    if "prepaid" not in appointment_columns:
        conn.execute("ALTER TABLE appointments ADD COLUMN prepaid INTEGER NOT NULL DEFAULT 0")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
    if "reply_source" not in columns:
        conn.execute("ALTER TABLE events ADD COLUMN reply_source TEXT")
    if "reply_intent" not in columns:
        conn.execute("ALTER TABLE events ADD COLUMN reply_intent TEXT")
        # Existing runs recorded the actual decline acknowledgement in the agent event.
        conn.execute("""
            UPDATE events AS msg SET reply_intent = 'decline'
            WHERE msg.kind = 'client' AND (
                SELECT substr(reply.body, 1, length('Хорошо, ' || msg.client_name || '. Запись на '))
                FROM events AS reply
                WHERE reply.case_id = msg.case_id AND reply.client_id = msg.client_id
                  AND reply.id > msg.id AND reply.kind IN ('client', 'agent')
                ORDER BY reply.id LIMIT 1
            ) = 'Хорошо, ' || msg.client_name || '. Запись на '
        """)
    conn.commit()


def seed(conn: sqlite3.Connection, businesses: tuple[Business, ...]) -> None:
    count = conn.execute("SELECT COUNT(*) AS n FROM businesses").fetchone()["n"]
    if count:
        return
    with conn:
        insert_businesses(conn, businesses)


def insert_businesses(conn: sqlite3.Connection, businesses: tuple[Business, ...]) -> None:
    for business in businesses:
        conn.execute(
            "INSERT INTO businesses (id, kind, name, city, deposit_rate) VALUES (?, ?, ?, ?, ?)",
            (
                business.id,
                business.kind,
                business.name,
                business.city,
                format(business.deposit_rate, "f"),
            ),
        )
        service = business.service
        conn.execute(
            """
            INSERT INTO services (business_id, id, name, price, currency, duration_minutes)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                business.id,
                service.id,
                service.name,
                format(service.price, "f"),
                service.currency,
                service.duration_minutes,
            ),
        )
        for person in business.people:
            conn.execute(
                """
                INSERT INTO clients (business_id, id, name, has_telegram, phone, email)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    business.id,
                    person.id,
                    person.name,
                    1 if person.has_telegram else 0,
                    person.phone,
                    person.email,
                ),
            )
            facts = person.facts
            conn.execute(
                """
                INSERT INTO client_facts (
                    business_id, client_id, time_not_before, time_not_after, preference, past_reply
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    business.id,
                    person.id,
                    facts.time_not_before,
                    facts.time_not_after,
                    facts.preference,
                    facts.past_reply,
                ),
            )
        freed = business.freed
        conn.execute(
            """
            INSERT INTO appointments (
                id, business_id, client_id, service_id, specialist, starts_at, status, role, prepaid
            ) VALUES (?, ?, ?, ?, ?, ?, 'booked', 'freed', 0)
            """,
            (
                freed.appointment_id,
                business.id,
                freed.cancelled_client_id,
                freed.service_id,
                freed.specialist,
                moment_iso(freed.starts_at),
            ),
        )
        for visit in business.visits:
            conn.execute(
                """
                INSERT INTO appointments (
                    id, business_id, client_id, service_id, specialist, starts_at, status, role, prepaid
                ) VALUES (?, ?, ?, ?, '', ?, 'booked', 'visit', ?)
                """,
                (
                    visit.id,
                    business.id,
                    visit.client_id,
                    visit.service_id,
                    moment_iso(visit.starts_at),
                    1 if visit.prepaid else 0,
                ),
            )


def parse_local(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        from ranshe.errors import PrecheckError

        raise PrecheckError(f"Время без часового пояса: {value}")
    return parsed


def decimal_of(value: str) -> Decimal:
    return Decimal(value)


class Store:
    """One connection. Handlers take the lock for each request."""

    def __init__(self, path: str):
        self.path = path
        self.conn = connect(path)
        self.lock = threading.Lock()
        init_db(self.conn)
