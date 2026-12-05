"""Pool rule and the words the agent says. The running demo goes through the FastAPI app."""

from datetime import datetime, timedelta
from decimal import Decimal

from ranshe.clock import format_moment
from ranshe.errors import PrecheckError
from ranshe.models import Business, Candidate, Excluded
from ranshe.money import money_string, rate_label

LATER_THAN = timedelta(days=7)


def find_pool(business: Business) -> tuple[tuple[Candidate, ...], tuple[Excluded, ...]]:
    people = {person.id: person for person in business.people}
    horizon = business.freed.starts_at + LATER_THAN
    chosen: list[Candidate] = []
    excluded: list[Excluded] = []
    for visit in business.visits:
        person = people[visit.client_id]
        if visit.service_id != business.service.id:
            excluded.append(Excluded(person.name, "другая услуга"))
            continue
        if visit.client_id == business.freed.cancelled_client_id:
            excluded.append(Excluded(person.name, "клиент отменённой записи"))
            continue
        if visit.starts_at < horizon:
            excluded.append(Excluded(person.name, "запись ближе семи дней"))
            continue
        chosen.append(Candidate(person, visit))
    chosen.sort(key=lambda item: (item.visit.starts_at, item.person.id))
    unique: list[Candidate] = []
    seen: set[str] = set()
    for candidate in chosen:
        if candidate.person.id in seen:
            continue
        seen.add(candidate.person.id)
        unique.append(candidate)
    if len(unique) < 3:
        raise PrecheckError("В пуле должно быть несколько клиентов на один слот.")
    return tuple(unique), tuple(excluded)


def invite_text(
    *,
    business_name: str,
    slot: datetime,
    service_name: str,
    specialist: str,
    later: datetime,
    client_name: str,
    rate: Decimal,
    price: Decimal,
    amount: Decimal,
) -> str:
    return (
        f"Здравствуйте, {client_name}!\n\n"
        f"{business_name}: освободилось {format_moment(slot)} — "
        f"{service_name}, {specialist}.\n"
        f"Ваша запись сейчас на {format_moment(later)}. "
        f"Можем перенести вас на это время.\n"
        f"Аванс {rate_label(rate)} от стоимости услуги "
        f"{money_string(price)} ₽ — к оплате {money_string(amount)} ₽.\n"
        f"Если берёте это время, напишите «беру». Если нет — напишите, что оставляете свою запись."
    )


def opening_text(business: Business, candidate: Candidate, amount) -> str:
    return invite_text(
        business_name=business.name,
        slot=business.freed.starts_at,
        service_name=business.service.name,
        specialist=business.freed.specialist,
        later=candidate.visit.starts_at,
        client_name=candidate.person.name,
        rate=business.deposit_rate,
        price=business.service.price,
        amount=amount,
    )
