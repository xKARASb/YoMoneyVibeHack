"""Load a synthetic YCLIENTS schedule. There is no live account and no webhook."""

import json
import re
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from ranshe.clock import MOSCOW
from ranshe.errors import PrecheckError
from ranshe.facts import PAST_REPLIES
from ranshe.models import Business, ClientFacts, FreedSlot, Person, Service, Step, Visit
from ranshe.money import deposit_amount

_PRICE = re.compile(r"\d+\.\d{2}")
_RATE = re.compile(r"0\.\d+")
_CLOCK = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def default_fixture_path() -> Path:
    return Path(__file__).resolve().parent.parent / "fixtures" / "yclients.json"


def load_businesses(path: Path, now: datetime | None = None) -> tuple[Business, ...]:
    if now is None:
        now = datetime.now(MOSCOW)
    if now.tzinfo is None:
        raise PrecheckError("Часы без часового пояса.")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as error:
        raise PrecheckError(f"Нет фикстуры: {path}") from error
    except json.JSONDecodeError as error:
        raise PrecheckError(f"Фикстура не JSON: {path}") from error
    if data.get("source") != "synthetic-yclients":
        raise PrecheckError("Этот срез читает только синтетический YCLIENTS, не живой аккаунт.")
    raw_businesses = data.get("businesses")
    if not isinstance(raw_businesses, list) or not raw_businesses:
        raise PrecheckError("В фикстуре нет бизнесов.")
    clock = now.astimezone(MOSCOW).replace(microsecond=0)
    return tuple(_business(item, clock) for item in raw_businesses)


def _business(raw: dict, now: datetime) -> Business:
    _require(raw, ("id", "kind", "name", "city", "deposit_rate", "service", "freed_slot", "visits", "people"), "business")
    if raw["kind"] not in {"clinic", "barbershop"}:
        raise PrecheckError("Бизнес в этом срезе — clinic или barbershop.")
    service = _service(raw["service"])
    rate_raw = raw["deposit_rate"]
    if not isinstance(rate_raw, str) or not _RATE.fullmatch(rate_raw):
        raise PrecheckError("Доля аванса — строка вроде 0.05, настройка бизнеса, не готовая сумма.")
    rate = Decimal(rate_raw)
    deposit_amount(service.price, rate)
    freed_raw = raw["freed_slot"]
    _require(
        freed_raw,
        ("appointment_id", "offset_hours", "specialist", "cancelled_client_id", "cancelled_client_name"),
        "freed_slot",
    )
    if freed_raw["offset_hours"] != 2:
        raise PrecheckError("Свободный слот precheck должен быть примерно через два часа.")
    people = tuple(_person(item) for item in raw["people"])
    known = {person.id for person in people}
    if freed_raw["cancelled_client_id"] not in known:
        raise PrecheckError("Отменивший клиент должен быть в справочнике людей.")
    visits = tuple(_visit(item, now, known, service.id) for item in raw["visits"])
    return Business(
        id=_text(raw["id"], "business.id"),
        kind=raw["kind"],
        name=_text(raw["name"], "business.name"),
        city=_text(raw["city"], "business.city"),
        deposit_rate=rate,
        service=service,
        freed=FreedSlot(
            appointment_id=_text(freed_raw["appointment_id"], "freed_slot.appointment_id"),
            starts_at=now + timedelta(hours=2),
            specialist=_text(freed_raw["specialist"], "freed_slot.specialist"),
            cancelled_client_id=freed_raw["cancelled_client_id"],
            cancelled_client_name=_text(freed_raw["cancelled_client_name"], "freed_slot.cancelled_client_name"),
            service_id=service.id,
        ),
        visits=visits,
        people=people,
    )


def _service(raw: dict) -> Service:
    _require(raw, ("id", "name", "price", "currency", "duration_minutes"), "service")
    if raw["currency"] != "RUB":
        raise PrecheckError("Валюта услуги в этом срезе — RUB.")
    price_raw = raw["price"]
    if not isinstance(price_raw, str) or not _PRICE.fullmatch(price_raw):
        raise PrecheckError("Цена услуги — строка с копейками, например 6800.00.")
    return Service(
        id=_text(raw["id"], "service.id"),
        name=_text(raw["name"], "service.name"),
        price=Decimal(price_raw),
        currency="RUB",
        duration_minutes=int(raw["duration_minutes"]),
    )


def _person(raw: dict) -> Person:
    _require(raw, ("id", "name", "has_telegram", "script"), "person")
    if not isinstance(raw["has_telegram"], bool):
        raise PrecheckError("has_telegram должен быть true или false.")
    phone = raw.get("phone")
    email = raw.get("email")
    return Person(
        id=_text(raw["id"], "person.id"),
        name=_text(raw["name"], "person.name"),
        has_telegram=raw["has_telegram"],
        phone=_text(phone, "person.phone") if phone else None,
        email=_text(email, "person.email") if email else None,
        script=_script(raw["script"]),
        facts=_facts(raw.get("facts"), raw["id"]),
    )


def _script(raw) -> tuple[Step, ...]:
    if not isinstance(raw, list):
        raise PrecheckError("Сценарий клиента должен быть массивом.")
    steps: list[Step] = []
    for item in raw:
        if not isinstance(item, dict):
            raise PrecheckError("Шаг сценария должен быть объектом.")
        if "say" in item:
            steps.append(Step("say", _text(item["say"], "script.say")))
        elif item.get("pay") is True:
            steps.append(Step("pay"))
        else:
            raise PrecheckError("Шаг сценария — say или pay.")
    return tuple(steps)


def _visit(raw: dict, now: datetime, known: set[str], primary_service: str) -> Visit:
    _require(raw, ("id", "client_id", "service_id", "offset_days"), "visit")
    if raw["client_id"] not in known:
        raise PrecheckError(f"Визит {raw.get('id')} ссылается на неизвестного клиента.")
    offset = raw["offset_days"]
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 1:
        raise PrecheckError("offset_days визита — целое число дней, не меньше одного.")
    service_id = _text(raw["service_id"], "visit.service_id")
    if service_id != primary_service and not service_id.startswith("svc-"):
        raise PrecheckError("Неизвестная услуга визита.")
    starts = now + timedelta(days=offset)
    clock = raw.get("clock")
    if clock is not None:
        if not isinstance(clock, str) or not _CLOCK.fullmatch(clock):
            raise PrecheckError("clock визита — время ЧЧ:ММ.")
        hour, minute = (int(part) for part in clock.split(":"))
        starts = starts.replace(hour=hour, minute=minute, second=0, microsecond=0)
    prepaid = raw.get("prepaid", False)
    if not isinstance(prepaid, bool):
        raise PrecheckError("prepaid визита — true или false.")
    return Visit(
        id=_text(raw["id"], "visit.id"),
        client_id=raw["client_id"],
        service_id=service_id,
        starts_at=starts,
        prepaid=prepaid,
    )


def _facts(raw, person_id: str) -> ClientFacts:
    if raw is None:
        return ClientFacts()
    if not isinstance(raw, dict):
        raise PrecheckError(f"facts клиента {person_id} должны быть объектом.")
    unknown = set(raw) - {"time_not_before", "time_not_after", "preference", "past_reply"}
    if unknown:
        raise PrecheckError(f"В facts клиента {person_id} лишние поля: {', '.join(sorted(unknown))}.")
    before = _optional_clock(raw.get("time_not_before"), f"{person_id}.time_not_before")
    after = _optional_clock(raw.get("time_not_after"), f"{person_id}.time_not_after")
    if before and after and before > after:
        raise PrecheckError(f"Окно клиента {person_id} начинается позже, чем заканчивается.")
    preference = raw.get("preference") or ""
    if preference:
        preference = _text(preference, f"{person_id}.preference")
    past = raw.get("past_reply") or ""
    if not isinstance(past, str) or past not in PAST_REPLIES:
        raise PrecheckError(
            f"past_reply клиента {person_id} — пусто или один из: "
            + ", ".join(sorted(item for item in PAST_REPLIES if item))
            + "."
        )
    return ClientFacts(
        time_not_before=before,
        time_not_after=after,
        preference=preference,
        past_reply=past,
    )


def _optional_clock(value, label: str) -> str | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str) or not _CLOCK.fullmatch(value):
        raise PrecheckError(f"{label} — время ЧЧ:ММ или пусто.")
    return value


def _require(obj: dict, keys: tuple[str, ...], label: str) -> None:
    if not isinstance(obj, dict):
        raise PrecheckError(f"{label} должен быть объектом.")
    missing = [key for key in keys if key not in obj]
    if missing:
        raise PrecheckError(f"В фикстуре {label} нет полей: {', '.join(missing)}.")


def _text(value, label: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\n" in value:
        raise PrecheckError(f"Поле {label} должно быть одной непустой строкой.")
    return value.strip()
