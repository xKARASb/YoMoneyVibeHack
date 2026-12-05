"""Reconcile a payment, then move one synthetic YCLIENTS visit.

create_payment returns pending and a confirmation URL. That is not a
payment. The visit moves only after get_payment says succeeded, the amount
is the business deposit, the currency is RUB, and the shop is the one in
YOOKASSA_SHOP_ID. A dry-run result is never succeeded and never moves a visit.
The two appointment updates commit together. A refund is a row for the
administrator; this module does not ask the payment service to refund.
"""

import sqlite3
from datetime import datetime, timedelta
from decimal import Decimal

OFFER_TTL = timedelta(minutes=15)
WAITING = frozenset({"pending", "waiting_for_capture"})

REASON_TAKEN = "Поздняя оплата: слот уже занят. Перенос не записан."
REASON_EXPIRED = "Поздняя оплата: срок предложения вышел. Перенос не записан."
REASON_MISMATCH = "Оплата не совпала с авансом, валютой или магазином. Перенос не записан."
REASON_MOVE = "Оплату увидели, но запись перенести не удалось. Перенос не записан."


def offer_deadline(now: datetime) -> datetime:
    return now + OFFER_TTL


def shop_matches(remote_shop: str | None, expected_shop: str) -> bool:
    """YOOKASSA_SHOP_ID names the token's shop.

    The live read echoes id, amount, and URL. A payload that names another
    shop does not match. A payload with no shop id matches only when the
    shop is configured.
    """
    expected = (expected_shop or "").strip()
    if not expected:
        return False
    if remote_shop and str(remote_shop).strip() != expected:
        return False
    return True


def reconcile_action(
    *,
    status: str,
    amount: Decimal,
    currency: str,
    deposit: Decimal,
    stored: Decimal,
    remote_shop: str | None,
    expected_shop: str,
    remote_url: str,
    stored_url: str,
) -> str:
    """wait, rebook, refund, or reject.

    pending and waiting_for_capture keep waiting. The slot stays free.
    Only succeeded with the deposit, RUB, and the same shop can rebook.
    Succeeded money that fails those checks is one refund case, not a visit.
    """
    money_ok = currency == "RUB" and amount == deposit and stored == deposit
    url_ok = not (stored_url and remote_url and remote_url != stored_url)
    named_conflict = bool(
        remote_shop
        and expected_shop
        and str(remote_shop).strip() != str(expected_shop).strip()
    )
    if status in WAITING:
        if money_ok and url_ok and not named_conflict:
            return "wait"
        return "reject"
    if status != "succeeded":
        return "reject"
    if money_ok and url_ok and shop_matches(remote_shop, expected_shop):
        return "rebook"
    return "refund"


def transfer_visit(conn, *, freed_id: str, visit_id: str, client_id: str) -> bool:
    """Move the client's visit onto the freed time and consume that slot.

    Both writes stay in the caller's transaction. A failed second write
    rolls the first one back, so the old time is never dropped on its own
    and the freed slot is never consumed on its own.
    """
    freed = conn.execute(
        "SELECT status, starts_at, specialist FROM appointments WHERE id = ?",
        (freed_id,),
    ).fetchone()
    visit = conn.execute(
        "SELECT status, client_id FROM appointments WHERE id = ?",
        (visit_id,),
    ).fetchone()
    if freed is None or visit is None:
        return False
    if freed["status"] != "cancelled" or visit["status"] != "booked":
        return False
    if visit["client_id"] != client_id:
        return False
    try:
        consumed = conn.execute(
            """
            UPDATE appointments
            SET status = 'rebooked'
            WHERE id = ? AND status = 'cancelled'
            """,
            (freed_id,),
        )
        moved = conn.execute(
            """
            UPDATE appointments
            SET starts_at = ?, specialist = ?
            WHERE id = ? AND client_id = ? AND status = 'booked'
            """,
            (freed["starts_at"], freed["specialist"], visit_id, client_id),
        )
    except sqlite3.Error:
        conn.rollback()
        return False
    if consumed.rowcount != 1 or moved.rowcount != 1:
        conn.rollback()
        return False
    return True


def review_reason(message: str) -> str:
    clean = " ".join(message.split())
    if len(clean) > 300:
        clean = clean[:300]
    folded = clean.casefold()
    if "receipt" in folded and "invalid_request" in folded:
        return (
            "ЮKassa отказала в платеже: чек обязателен, а у MCP нет поля чека. "
            "Ссылка не отправлена, слот не занят. "
            f"Касса: {clean}"
        )
    return f"Платёж не создан, ссылка не отправлена, слот не занят. Касса: {clean}"
