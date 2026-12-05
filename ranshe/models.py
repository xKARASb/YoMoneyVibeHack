"""Schedule and dialogue objects. The schedule source is synthetic YCLIENTS."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal


@dataclass(frozen=True)
class Service:
    id: str
    name: str
    price: Decimal
    currency: str
    duration_minutes: int


@dataclass(frozen=True)
class Step:
    kind: str
    text: str = ""


@dataclass(frozen=True)
class Person:
    id: str
    name: str
    has_telegram: bool
    phone: str | None
    email: str | None
    script: tuple[Step, ...]


@dataclass(frozen=True)
class Visit:
    id: str
    client_id: str
    service_id: str
    starts_at: datetime


@dataclass(frozen=True)
class FreedSlot:
    appointment_id: str
    starts_at: datetime
    specialist: str
    cancelled_client_id: str
    cancelled_client_name: str
    service_id: str


@dataclass(frozen=True)
class Business:
    id: str
    kind: str
    name: str
    city: str
    deposit_rate: Decimal
    service: Service
    freed: FreedSlot
    visits: tuple[Visit, ...]
    people: tuple[Person, ...]


@dataclass(frozen=True)
class Candidate:
    person: Person
    visit: Visit


@dataclass(frozen=True)
class Excluded:
    name: str
    reason: str


@dataclass(frozen=True)
class Event:
    kind: str
    client_id: str
    client_name: str
    channel: str
    mode: str
    text: str
