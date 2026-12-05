"""The administrator agent: find the pool, talk to all of them, first payment takes the slot."""

from dataclasses import dataclass
from datetime import timedelta

from ranshe.channels import Conversation, DeliveryLog
from ranshe.clock import format_moment
from ranshe.errors import PrecheckError
from ranshe.interpret import ReplyReader
from ranshe.models import Business, Candidate, Event, Excluded
from ranshe.money import deposit_amount, money_string, rate_label
from ranshe.yookassa import Invoice

LATER_THAN = timedelta(days=7)


@dataclass(frozen=True)
class Report:
    business: Business
    pool: tuple[Candidate, ...]
    excluded: tuple[Excluded, ...]
    events: tuple[Event, ...]
    declined: tuple[str, ...]
    winner: str
    amount_label: str
    link: str
    invoice_mode: str
    payment_mode: str
    told_slot_gone: tuple[str, ...]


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


def opening_text(business: Business, candidate: Candidate, amount) -> str:
    return (
        f"Здравствуйте, {candidate.person.name}!\n\n"
        f"{business.name}: освободилось {format_moment(business.freed.starts_at)} — "
        f"{business.service.name}, {business.freed.specialist}.\n"
        f"Ваша запись сейчас на {format_moment(candidate.visit.starts_at)}. "
        f"Можем перенести вас на это время.\n"
        f"Аванс {rate_label(business.deposit_rate)} от стоимости услуги "
        f"{money_string(business.service.price)} ₽ — к оплате {money_string(amount)} ₽.\n"
        f"Если берёте это время, напишите «беру». Если нет — напишите, что оставляете свою запись."
    )


def run_business(business: Business, *, invoicer, log: DeliveryLog, reader: ReplyReader) -> Report:
    pool, excluded = find_pool(business)
    amount = deposit_amount(business.service.price, business.deposit_rate)
    conversations = [
        Conversation(business.id, business.name, candidate.person, log) for candidate in pool
    ]
    by_id = {candidate.person.id: candidate for candidate in pool}
    events: list[Event] = []

    def record(kind: str, convo: Conversation, mode: str, text: str) -> None:
        events.append(
            Event(kind, convo.person.id, convo.person.name, convo.channel, mode, text)
        )

    # Invitations go out together. Replies are read only after every opening is sent.
    openings = [
        (convo, opening_text(business, by_id[convo.person.id], amount)) for convo in conversations
    ]
    for convo, text in openings:
        mode, delivered = convo.agent(text)
        record("open", convo, mode, delivered)

    invoice: Invoice | None = None
    invoiced_id: str | None = None
    winner: Conversation | None = None
    declined: list[str] = []

    for convo in conversations:
        if winner is not None:
            break
        candidate = by_id[convo.person.id]
        for step in convo.person.script:
            if winner is not None:
                break
            if step.kind == "say":
                convo.client(step.text)
                record("client", convo, "script", step.text)
                intent = reader.interpret(step.text)
                if intent == "decline":
                    reply = (
                        f"Хорошо, {convo.person.name}. Запись на "
                        f"{format_moment(candidate.visit.starts_at)} остаётся."
                    )
                    mode, delivered = convo.agent(reply)
                    record("agent", convo, mode, delivered)
                    declined.append(convo.person.name)
                elif intent == "agree":
                    if invoice is not None:
                        reply = (
                            f"{convo.person.name}, счёт на это время уже выставлен другому клиенту. "
                            "Вторую ссылку не отправляю."
                        )
                        mode, delivered = convo.agent(reply)
                        record("agent", convo, mode, delivered)
                        continue
                    invoice = invoicer.create_deposit(
                        business_id=business.id,
                        service_name=business.service.name,
                        price=business.service.price,
                        rate=business.deposit_rate,
                        amount=amount,
                        expires_at=business.freed.starts_at,
                    )
                    invoiced_id = convo.person.id
                    reply = (
                        f"{convo.person.name}, фиксирую {format_moment(business.freed.starts_at)}. "
                        f"Аванс {rate_label(business.deposit_rate)} — {money_string(amount)} ₽.\n"
                        f"Ссылка на счёт: {invoice.url}"
                    )
                    mode, delivered = convo.agent(reply)
                    record("agent", convo, mode, delivered)
                    record("invoice", convo, invoice.mode, invoice.url)
                else:
                    raise PrecheckError(
                        f"Ответ {convo.person.name} не разобран. Счёт не создаётся."
                    )
            elif step.kind == "pay":
                if invoice is None or invoiced_id != convo.person.id:
                    raise PrecheckError(f"{convo.person.name} платит без согласия и счёта.")
                payment_mode = "dry-run" if invoice.mode == "dry-run" else "scripted-demo"
                note = (
                    "Учебный прогон: оплату засчитали первой, денег через ЮKassa не списывали."
                    if payment_mode == "dry-run"
                    else "Учебный прогон сценария: ссылка на счёт создана, статус succeeded в ЮKassa не подтверждался."
                )
                reply = (
                    f"{note} {convo.person.name}, время {format_moment(business.freed.starts_at)} "
                    "в этом сценарии за вами."
                )
                mode, delivered = convo.agent(reply)
                record("payment", convo, payment_mode, delivered)
                winner = convo
            else:
                raise PrecheckError("Неизвестный шаг сценария.")

    if winner is None or invoice is None:
        raise PrecheckError("В истории никто не оплатил аванс. Слот не занят.")

    told: list[str] = []
    for convo in conversations:
        if convo.person.id == winner.person.id:
            continue
        candidate = by_id[convo.person.id]
        reply = (
            f"{convo.person.name}, время {format_moment(business.freed.starts_at)} уже занято. "
            f"Ваша запись на {format_moment(candidate.visit.starts_at)} без изменений."
        )
        mode, delivered = convo.agent(reply)
        record("slot_gone", convo, mode, delivered)
        told.append(convo.person.name)

    return Report(
        business=business,
        pool=pool,
        excluded=excluded,
        events=tuple(events),
        declined=tuple(declined),
        winner=winner.person.name,
        amount_label=f"{money_string(amount)} {business.service.currency}",
        link=invoice.url,
        invoice_mode=invoice.mode,
        payment_mode="dry-run" if invoice.mode == "dry-run" else "scripted-demo",
        told_slot_gone=tuple(told),
    )
