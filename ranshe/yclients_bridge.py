"""Schedule reads and record writes through the YCLIENTS client.

The dialogue stays with the reply reader. This module only loads who is
booked later, checks that the freed minute is actually free, and moves the
winner's record after a reconciled payment.
"""

from datetime import datetime, timedelta

from fastapi import HTTPException

from ranshe.clock import MOSCOW
from ranshe.errors import PrecheckError
from ranshe.facts import fields_from_custom, pack_visit
from ranshe.yclients_api import YClientsClient, _configured, company_map_from_env


class YClientsAccess:
    def __init__(self, client: YClientsClient):
        self.client = client

    def pool_visits(self, conn, business_id: str, appointment_id: str, slot: datetime) -> list[dict]:
        company_id = self.client.company_id_for(business_id)
        self.client.get_company(company_id)
        self.client.list_services(company_id)
        self.client.list_staff(company_id)
        self.client.get_webhook_settings(company_id)
        self.client.search_clients(company_id, page=1, page_size=200)
        listed = self._all_records(company_id)
        freed = next((item for item in listed if str(item.get("api_id") or "") == appointment_id), None)
        if freed is None:
            raise HTTPException(409, "В YCLIENTS нет записи этого слота.")
        if not freed.get("deleted"):
            self.client.delete_record(company_id, int(freed["id"]))
            freed = self.client.get_record(company_id, int(freed["id"]))["data"]
        else:
            self.client.get_record(company_id, int(freed["id"]))
        staff_id = int(freed["staff_id"])
        service_id = int(freed["services"][0]["id"])
        client = freed.get("client") or {}
        if client.get("id"):
            self.client.get_client(company_id, int(client["id"]))
        day = slot.astimezone(MOSCOW).date().isoformat()
        self.client.book_dates(company_id, staff_id=staff_id, service_ids=[service_id], date=day)
        times = self.client.book_times(company_id, staff_id, day, service_ids=[service_id])
        if not any(_near(item.get("time"), slot) for item in times.get("data") or []):
            raise HTTPException(409, "В YCLIENTS это время уже не свободно.")
        local = {
            row["id"]: row
            for row in conn.execute(
                "SELECT * FROM appointments WHERE business_id = ?",
                (business_id,),
            )
        }
        people = {
            row["id"]: row
            for row in conn.execute(
                "SELECT * FROM clients WHERE business_id = ?",
                (business_id,),
            )
        }
        visits = []
        for record in listed:
            if record.get("deleted"):
                continue
            api_id = str(record.get("api_id") or "")
            if not api_id or api_id == appointment_id:
                continue
            appointment = local.get(api_id)
            if appointment is None:
                continue
            person = people[appointment["client_id"]]
            client = record.get("client") or {}
            fields = fields_from_custom(client.get("custom_fields"))
            visits.append(
                pack_visit(
                    visit_id=api_id,
                    client_id=appointment["client_id"],
                    service_id=appointment["service_id"],
                    starts_at=record["datetime"],
                    name=person["name"],
                    has_telegram=person["has_telegram"],
                    phone=person["phone"],
                    email=person["email"],
                    prepaid=record.get("prepaid"),
                    time_not_before=fields["time_not_before"],
                    time_not_after=fields["time_not_after"],
                    preference=fields["preference"],
                    past_reply=fields["past_reply"],
                    slot=slot,
                )
            )
        visits.sort(key=lambda item: (item["starts_at"], item["client_id"]))
        return visits

    def move_visit(
        self,
        *,
        business_id: str,
        visit_id: str,
        starts_at: datetime,
        specialist: str,
        seance_length: int,
    ) -> None:
        company_id = self.client.company_id_for(business_id)
        staff = self.client.list_staff(company_id)["data"]
        match = next((item for item in staff if item.get("name") == specialist), None)
        if match is None:
            raise PrecheckError("В YCLIENTS нет сотрудника освободившегося слота.")
        record = next(
            (
                item
                for item in self._all_records(company_id)
                if str(item.get("api_id") or "") == visit_id and not item.get("deleted")
            ),
            None,
        )
        if record is None:
            raise PrecheckError("В YCLIENTS нет записи, которую нужно перенести.")
        client = record.get("client") or {}
        services = [
            {
                "id": item["id"],
                "first_cost": item.get("first_cost", item.get("cost")),
                "discount": item.get("discount", 0),
                "cost": item.get("cost"),
            }
            for item in record.get("services") or []
        ]
        self.client.update_record(
            company_id,
            int(record["id"]),
            {
                "staff_id": int(match["id"]),
                "services": services,
                "client": {
                    "phone": client.get("phone") or "",
                    "name": client.get("name") or "",
                    "email": client.get("email") or "",
                },
                "datetime": starts_at.astimezone(MOSCOW).strftime("%Y-%m-%d %H:%M:%S"),
                "seance_length": seance_length,
                "save_if_busy": False,
                "send_sms": False,
                "comment": record.get("comment") or "",
                "attendance": 2,
                "api_id": visit_id,
            },
        )

    def _all_records(self, company_id: int) -> list[dict]:
        page = 1
        found: list[dict] = []
        while True:
            payload = self.client.list_records(company_id, page=page, count=200, with_deleted=1)
            batch = payload.get("data") or []
            found.extend(batch)
            total = (payload.get("meta") or {}).get("total_count", len(found))
            if not batch or len(found) >= total:
                return found
            page += 1


def build_access(env) -> YClientsAccess | None:
    if not _configured(env):
        return None
    base = str(env.get("YCLIENTS_BASE_URL") or "").strip()
    partner = str(env.get("YCLIENTS_PARTNER_TOKEN") or "").strip()
    user = str(env.get("YCLIENTS_USER_TOKEN") or "").strip()
    companies = company_map_from_env(env)
    if not (base and partner and user and (companies.default_id is not None or companies.by_business)):
        raise PrecheckError(
            "Задайте YCLIENTS_BASE_URL, YCLIENTS_PARTNER_TOKEN, YCLIENTS_USER_TOKEN "
            "и YCLIENTS_COMPANY_ID или YCLIENTS_COMPANIES."
        )
    client = YClientsClient(
        base_url=base,
        partner_token=partner,
        user_token=user,
        companies=companies,
    )
    return YClientsAccess(client)


def _near(label, slot: datetime) -> bool:
    if not isinstance(label, str) or len(label) < 4 or ":" not in label:
        return False
    hour_text, minute_text = label.split(":", 1)
    try:
        hour, minute = int(hour_text), int(minute_text)
    except ValueError:
        return False
    local = slot.astimezone(MOSCOW)
    candidate = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    return abs(candidate - local) <= timedelta(seconds=120)
