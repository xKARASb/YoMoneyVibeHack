"""Drive the precheck story through the HTTP app."""

import json
from pathlib import Path

from ranshe.errors import PrecheckError


def play(client, fixture_path: Path, only: set[str] | None = None) -> list[dict]:
    data = json.loads(Path(fixture_path).read_text(encoding="utf-8"))
    scripts: dict[str, list] = {}
    appointment_ids: list[str] = []
    for business in data["businesses"]:
        if only and business["kind"] not in only and business["id"] not in only:
            continue
        appointment_ids.append(business["freed_slot"]["appointment_id"])
        for person in business["people"]:
            scripts[person["id"]] = person.get("script") or []
    if not appointment_ids:
        raise PrecheckError("Нет такого бизнеса в фикстуре. Запустите без аргумента, чтобы пройти оба.")
    reports = []
    for appointment_id in appointment_ids:
        opened = client.post(f"/yclients/appointments/{appointment_id}/cancel", json={})
        _ok(opened)
        payload = opened.json()
        payment_id = None
        done = False
        for dialogue in payload["dialogues"]:
            if done:
                break
            for step in scripts.get(dialogue["client_id"], []):
                if "say" in step:
                    message = client.post(
                        f"/chat/{dialogue['id']}/messages",
                        json={"text": step["say"]},
                    )
                    _ok(message)
                    payment_id = message.json().get("payment_id") or payment_id
                elif step.get("pay") is True:
                    if not payment_id:
                        raise PrecheckError(f"{dialogue['client_name']} платит без ссылки на оплату.")
                    confirmed = client.post(f"/payments/{payment_id}/confirm", json={})
                    _ok(confirmed)
                    done = True
                    break
                else:
                    raise PrecheckError("Шаг сценария — say или pay.")
        case = client.get(f"/cases/{payload['case_id']}")
        _ok(case)
        reports.append(case.json())
    return reports


def _ok(response) -> None:
    if response.status_code >= 400:
        raise PrecheckError(response.text)
