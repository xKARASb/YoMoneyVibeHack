"""Clock labels for Europe/Moscow."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ranshe.errors import PrecheckError

try:
    MOSCOW = ZoneInfo("Europe/Moscow")
except ZoneInfoNotFoundError:
    MOSCOW = timezone(timedelta(hours=3))

MONTHS = (
    "января",
    "февраля",
    "марта",
    "апреля",
    "мая",
    "июня",
    "июля",
    "августа",
    "сентября",
    "октября",
    "ноября",
    "декабря",
)


def format_moment(moment: datetime) -> str:
    local = moment.astimezone(MOSCOW)
    return (
        f"{local.day} {MONTHS[local.month - 1]} {local.year}, "
        f"{local:%H:%M} (Europe/Moscow)"
    )


def moment_iso(moment: datetime) -> str:
    return moment.astimezone(MOSCOW).replace(microsecond=0).isoformat()


def iso_utc(moment: datetime) -> str:
    if moment.tzinfo is None:
        raise PrecheckError("Время без часового пояса.")
    utc = moment.astimezone(timezone.utc).replace(microsecond=0)
    return utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_utc(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        raise PrecheckError(f"Срок без часового пояса: {value}")
    return parsed.astimezone(timezone.utc)
