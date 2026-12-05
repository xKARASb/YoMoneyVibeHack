"""Checks around the chat model. Amounts, the slot, and the payment stay in other modules.

A model reply that names another clock or another sum is not sent. A payment
function is accepted only for the offered slot and the configured deposit.
Chat completions are counted per case; past the cap the chat ends politely.
"""

import re
import sqlite3
from decimal import Decimal, InvalidOperation

CHAT_CALL_BUDGET = 8
CHAT_TIMEOUT = 25
MODEL_FALLBACK = "Сейчас не удаётся получить ответ. Попробуйте ещё раз."
TURN_CAP_REPLY = "Спасибо. На этом диалог по этому окну закончен, ссылку не отправляю."

SCHEMA = """
CREATE TABLE IF NOT EXISTS model_budgets (
    case_id TEXT PRIMARY KEY,
    chat_calls INTEGER NOT NULL
);
"""

_CLOCK = re.compile(r"\b(\d{1,2})[:.](\d{2})\b")
_PREP_HOUR = re.compile(
    r"(?:в|к|после|до|на)\s+(\d{1,2})(?:[:.](\d{2}))?\b(?!\s*(?:мин|дн|руб|%|₽))",
    re.IGNORECASE,
)
_MONEY = re.compile(
    r"(\d{1,3}(?:[ \u00a0]\d{3})+|\d+)(?:[.,](\d{1,2}))?\s*(?:₽|руб(?:лей|ля|ль)?|р\.)",
    re.IGNORECASE,
)
_KOPECKS = re.compile(r"(?<![\d \u00a0])(\d+)[.,](\d{2})\b")
_HOUR_WORDS = {
    "час": 1,
    "два": 2,
    "двух": 2,
    "три": 3,
    "трех": 3,
    "четыре": 4,
    "четырех": 4,
    "пять": 5,
    "пяти": 5,
    "шесть": 6,
    "шести": 6,
    "семь": 7,
    "семи": 7,
    "восемь": 8,
    "восьми": 8,
    "девять": 9,
    "девяти": 9,
    "десять": 10,
    "десяти": 10,
    "одиннадцать": 11,
    "одиннадцати": 11,
    "двенадцать": 12,
    "двенадцати": 12,
}
_SPOKEN = re.compile(
    r"(?:в|к|после|до|на)\s+("
    + "|".join(sorted(_HOUR_WORDS, key=len, reverse=True))
    + r")\b",
    re.IGNORECASE,
)


def chat_calls(conn: sqlite3.Connection, case_id: str) -> int:
    row = conn.execute(
        "SELECT chat_calls FROM model_budgets WHERE case_id = ?",
        (case_id,),
    ).fetchone()
    return int(row["chat_calls"]) if row else 0


def spend_chat_call(conn: sqlite3.Connection, case_id: str) -> int:
    current = chat_calls(conn, case_id) + 1
    conn.execute(
        """
        INSERT INTO model_budgets (case_id, chat_calls) VALUES (?, ?)
        ON CONFLICT(case_id) DO UPDATE SET chat_calls = excluded.chat_calls
        """,
        (case_id, current),
    )
    return current


def payment_arguments_match(arguments, facts: dict) -> bool:
    """The call names the offered slot, and any amount it names is the deposit."""

    if not isinstance(arguments, dict):
        return False
    if arguments.get("start_at") != facts.get("offered_start"):
        return False
    if "amount" not in arguments or arguments.get("amount") in (None, ""):
        return True
    return _same_money(arguments.get("amount"), facts.get("deposit"))


def prose_conflicts(text: str, facts: dict) -> bool:
    return _foreign_clock(text, facts) or _foreign_amount(text, facts)


def safe_window_reply(facts: dict) -> str:
    offered = facts.get("offered_time")
    if offered:
        return f"Доступное окно — {offered}. Вам подходит это время?"
    return facts.get("status_detail") or "Для переноса доступно только предложенное окно."


def replacement_reply(facts: dict) -> str:
    """Closed offers and a taken link use the server sentence, not a new question."""

    if facts.get("offer_status", "open") != "open" or not facts.get("payment_available", True):
        return facts.get("status_detail") or safe_window_reply(facts)
    return safe_window_reply(facts)


def _fold(text: str) -> str:
    return text.casefold().replace("ё", "е")


def _allowed_clocks(facts: dict) -> set[tuple[int, int]]:
    found: set[tuple[int, int]] = set()
    for key in ("offered_start", "current_start"):
        value = facts.get(key)
        if not isinstance(value, str):
            continue
        match = re.search(r"(\d{2}):(\d{2})$", value.strip())
        if match:
            found.add((int(match.group(1)), int(match.group(2))))
    return found


def _spoken_hours(base: int) -> set[int]:
    if base == 12:
        return {0, 12}
    if base < 12:
        return {base, base + 12}
    return {base}


def _clock_allowed(hour: int, minute: int | None, allowed: set[tuple[int, int]]) -> bool:
    if hour > 23 or (minute is not None and minute > 59):
        return True
    if not allowed:
        return False
    if minute is None:
        return any(clock[0] == hour for clock in allowed)
    return (hour, minute) in allowed


def _foreign_clock(text: str, facts: dict) -> bool:
    folded = _fold(text)
    allowed = _allowed_clocks(facts)
    for match in _CLOCK.finditer(folded):
        if not _clock_allowed(int(match.group(1)), int(match.group(2)), allowed):
            return True
    for match in _PREP_HOUR.finditer(folded):
        minute = int(match.group(2)) if match.group(2) else None
        if not _clock_allowed(int(match.group(1)), minute, allowed):
            return True
    for match in _SPOKEN.finditer(folded):
        hours = _spoken_hours(_HOUR_WORDS[match.group(1)])
        if not any(_clock_allowed(hour, None, allowed) for hour in hours):
            return True
    return False


def _same_money(value, expected) -> bool:
    if expected in (None, ""):
        return False
    try:
        target = Decimal(str(expected)).quantize(Decimal("0.01"))
    except InvalidOperation:
        return False
    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        return False
    text = str(value).strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
    text = re.sub(r"(?:₽|руб\w*)$", "", text, flags=re.IGNORECASE)
    try:
        return Decimal(text).quantize(Decimal("0.01")) == target
    except InvalidOperation:
        return False


def _money_values(text: str) -> list[Decimal]:
    values: list[Decimal] = []
    for pattern in (_MONEY, _KOPECKS):
        for match in pattern.finditer(text):
            whole = match.group(1).replace(" ", "").replace("\u00a0", "")
            fraction = match.group(2) or "0"
            try:
                values.append(Decimal(f"{whole}.{fraction}"))
            except InvalidOperation:
                continue
    return values


def _foreign_amount(text: str, facts: dict) -> bool:
    allowed: set[Decimal] = set()
    for key in ("price", "deposit"):
        raw = facts.get(key)
        if raw in (None, ""):
            continue
        try:
            allowed.add(Decimal(str(raw)).quantize(Decimal("0.01")))
        except InvalidOperation:
            continue
    if not allowed:
        return False
    for amount in _money_values(text):
        if amount.quantize(Decimal("0.01")) not in allowed:
            return True
    return False
