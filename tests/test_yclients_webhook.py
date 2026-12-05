"""Synthetic YCLIENTS record webhook. A repeated delivery opens one case.

Run from the repository root:

    python3 -m unittest tests.test_yclients_webhook
"""

import os
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from ranshe.app import create_app  # noqa: E402
from ranshe.clock import MOSCOW  # noqa: E402
from ranshe.schedule import default_fixture_path  # noqa: E402
from ranshe.yclients_webhook import WEBHOOK_PATH  # noqa: E402

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=MOSCOW)
FIXTURE = default_fixture_path()
PHONE = "+79990001122"
EMAIL = "webhook-secret@example.invalid"


def open_app():
    fd, path = tempfile.mkstemp(prefix="ranshe-webhook-", suffix=".sqlite")
    os.close(fd)
    app = create_app(path, FIXTURE, now=NOW, env={})
    return app, path


def record(company_id, resource_id, status, data):
    return {
        "company_id": company_id,
        "resource": "record",
        "resource_id": resource_id,
        "status": status,
        "data": data,
    }


def clinic_delete():
    """Delete shape from the YCLIENTS record webhook, pointed at the fixture slot."""

    return record(
        997441,
        1561921428,
        "delete",
        {
            "id": 1561921428,
            "company_id": 997441,
            "staff_id": 3094597,
            "deleted": True,
            "attendance": -1,
            "api_id": "apt-clinic-freed",
            "datetime": "2026-12-05T14:00:00+03:00",
            "last_change_date": "2026-12-05T15:00:00+03:00",
            "services": [{"id": 25184394, "title": "Первичный приём терапевта", "cost": 6800}],
            "client": {
                "id": 15,
                "name": "Павел Ершов",
                "phone": PHONE,
                "email": EMAIL,
            },
        },
    )


class WebhookTest(unittest.TestCase):
    def tearDown(self):
        app = getattr(self, "app", None)
        path = getattr(self, "db_path", None)
        if app is not None:
            app.state.store.conn.close()
        if path and os.path.exists(path):
            os.remove(path)

    def test_delete_starts_one_case_when_the_webhook_is_delivered_twice(self):
        self.app, self.db_path = open_app()
        payload = clinic_delete()
        with TestClient(self.app) as client:
            first = client.post(WEBHOOK_PATH, json=payload)
            self.assertEqual(first.status_code, 200, first.text)
            opened = first.json()
            after_first = _counts(self.app)
            second = client.post(WEBHOOK_PATH, json=payload)
            self.assertEqual(second.status_code, 200, second.text)
            replay = second.json()
            case = client.get(f"/cases/{opened['case_id']}")
            self.assertEqual(case.status_code, 200, case.text)
            again = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={})
            appointments = client.get("/yclients/appointments").json()["appointments"]

        direct_app, direct_path = open_app()
        try:
            with TestClient(direct_app) as direct:
                cancelled = direct.post("/yclients/appointments/apt-clinic-freed/cancel", json={})
                self.assertEqual(cancelled.status_code, 200, cancelled.text)
                direct_case = cancelled.json()
        finally:
            direct_app.state.store.conn.close()
            os.remove(direct_path)

        self.assertTrue(opened["accepted"])
        self.assertFalse(opened["duplicate"])
        self.assertTrue(opened["case_started"])
        self.assertEqual(opened["status"], "delete")
        self.assertEqual(opened["resource_id"], 1561921428)
        self.assertIn("2026-12-05T15:00:00+03:00", opened["event_key"])
        self.assertEqual(opened["slot"]["appointment_id"], "apt-clinic-freed")
        self.assertEqual(opened["slot"]["status"], "cancelled")
        self.assertTrue(replay["duplicate"])
        self.assertFalse(replay["case_started"])
        self.assertEqual(replay["event_key"], opened["event_key"])
        self.assertEqual(replay["case_id"], opened["case_id"])
        self.assertEqual(replay["slot"], opened["slot"])
        self.assertEqual(_counts(self.app), after_first)
        self.assertEqual(after_first["cases"], 1)
        self.assertEqual(after_first["webhook_events"], 1)
        body = case.json()
        self.assertEqual(body["case_id"], opened["case_id"])
        self.assertEqual(body["status"], "open")
        self.assertEqual(body["amount"], "340.00 RUB")
        self.assertEqual(
            [item["client_name"] for item in body["pool"]],
            [item["client_name"] for item in direct_case["pool"]],
        )
        self.assertEqual(body["excluded"], direct_case["excluded"])
        self.assertEqual(
            [(item["client_name"], item["channel"]) for item in body["events"] if item["kind"] == "open"],
            [(item["client_name"], item["channel"]) for item in direct_case["events"] if item["kind"] == "open"],
        )
        self.assertEqual(again.status_code, 409)
        self.assertIn(opened["case_id"], again.json()["detail"])
        freed = next(item for item in appointments if item["id"] == "apt-clinic-freed")
        self.assertEqual(freed["status"], "cancelled")
        stored = self.app.state.store.conn.execute(
            "SELECT payload FROM yclients_webhook_events"
        ).fetchone()
        self.assertNotIn(PHONE, stored["payload"])
        self.assertNotIn(EMAIL, stored["payload"])
        self.assertNotIn(PHONE, first.text)
        self.assertNotIn(EMAIL, first.text)

    def test_create_and_update_are_stored_without_opening_a_case(self):
        self.app, self.db_path = open_app()
        unknown = record(
            997441,
            7,
            "create",
            {"api_id": "no-such-appointment", "comment": "новая"},
        )
        reordered = {
            "data": {"comment": "новая", "api_id": "no-such-appointment"},
            "status": "create",
            "resource_id": 7,
            "resource": "record",
            "company_id": 997441,
        }
        created = record(
            997441,
            2001,
            "create",
            {
                "id": 2001,
                "company_id": 997441,
                "api_id": "apt-clinic-marina",
                "attendance": 0,
                "date": "2026-12-26 12:00:00",
                "services": [{"id": 1, "title": "Первичный приём терапевта", "cost": 6800}],
            },
        )
        updated = record(
            997441,
            2001,
            "update",
            {
                "id": 2001,
                "comment": "перенесли комментарий",
                "api_id": "apt-clinic-marina",
                "last_change_date": "2026-12-05T15:30:00+03:00",
            },
        )
        removed_visit = record(
            997441,
            2002,
            "delete",
            {"id": 2002, "deleted": True, "api_id": "apt-clinic-ilya"},
        )
        with TestClient(self.app) as client:
            first = client.post(WEBHOOK_PATH, json=unknown)
            second = client.post(WEBHOOK_PATH, json=reordered)
            create = client.post(WEBHOOK_PATH, json=created)
            update = client.post(WEBHOOK_PATH, json=updated)
            visit = client.post(WEBHOOK_PATH, json=removed_visit)
            appointments = client.get("/yclients/appointments").json()["appointments"]
        self.assertEqual(first.status_code, 200, first.text)
        self.assertFalse(first.json()["case_started"])
        self.assertIsNone(first.json()["slot"])
        self.assertTrue(second.json()["duplicate"])
        self.assertEqual(second.json()["event_key"], first.json()["event_key"])
        self.assertFalse(create.json()["case_started"])
        self.assertEqual(create.json()["slot"]["status"], "booked")
        self.assertFalse(update.json()["case_started"])
        self.assertFalse(update.json()["duplicate"])
        self.assertEqual(visit.status_code, 200, visit.text)
        self.assertFalse(visit.json()["case_started"])
        self.assertIsNone(visit.json()["case_id"])
        self.assertEqual(_counts(self.app)["cases"], 0)
        self.assertEqual(_counts(self.app)["webhook_events"], 4)
        marina = next(item for item in appointments if item["id"] == "apt-clinic-marina")
        ilya = next(item for item in appointments if item["id"] == "apt-clinic-ilya")
        self.assertEqual(marina["status"], "booked")
        self.assertEqual(ilya["status"], "booked")

    def test_attendance_update_cancels_the_barbershop_slot_once(self):
        self.app, self.db_path = open_app()
        comment = record(
            88001,
            42,
            "update",
            {
                "id": 42,
                "api_id": "apt-barber-freed",
                "comment": "клиент написал",
                "last_change_date": "2026-12-05T16:00:00+03:00",
            },
        )
        cancel = record(
            88001,
            42,
            "update",
            {
                "id": 42,
                "api_id": "apt-barber-freed",
                "attendance": -1,
                "comment": "клиент отменил",
                "last_change_date": "2026-12-05T16:10:00+03:00",
            },
        )
        with TestClient(self.app) as client:
            noted = client.post(WEBHOOK_PATH, json=comment)
            first = client.post(WEBHOOK_PATH, json=cancel)
            second = client.post(WEBHOOK_PATH, json=cancel)
            case = client.get(f"/cases/{first.json()['case_id']}").json()
        self.assertFalse(noted.json()["case_started"])
        self.assertEqual(noted.json()["slot"]["status"], "booked")
        self.assertTrue(first.json()["case_started"])
        self.assertEqual(first.json()["slot"]["status"], "cancelled")
        self.assertTrue(second.json()["duplicate"])
        self.assertEqual(second.json()["case_id"], first.json()["case_id"])
        self.assertEqual(_counts(self.app)["cases"], 1)
        self.assertEqual(_counts(self.app)["webhook_events"], 2)
        self.assertEqual(case["kind"], "barbershop")
        self.assertEqual(case["amount"], "120.00 RUB")
        self.assertEqual(case["status"], "open")

    def test_webhook_after_the_synthetic_cancel_does_not_open_another_case(self):
        self.app, self.db_path = open_app()
        with TestClient(self.app) as client:
            cancelled = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={})
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            posted = client.post(WEBHOOK_PATH, json=clinic_delete())
            replay = client.post(WEBHOOK_PATH, json=clinic_delete())
        self.assertEqual(posted.status_code, 200, posted.text)
        self.assertFalse(posted.json()["case_started"])
        self.assertEqual(posted.json()["case_id"], cancelled.json()["case_id"])
        self.assertEqual(posted.json()["slot"]["status"], "cancelled")
        self.assertTrue(replay.json()["duplicate"])
        self.assertEqual(_counts(self.app)["cases"], 1)

    def test_rejects_a_body_that_is_not_a_record_webhook(self):
        self.app, self.db_path = open_app()
        samples = [
            {},
            [],
            record(997441, 5, "create", {}),
            {"company_id": 1, "resource": "staff", "resource_id": 2, "status": "create", "data": {}},
            {"company_id": True, "resource": "record", "resource_id": 2, "status": "create", "data": {}},
            {"company_id": 1, "resource": "record", "resource_id": 2, "status": "cancel", "data": {}},
            {"company_id": 1, "resource": "record", "resource_id": 2, "status": "delete", "data": []},
            {"company_id": 1, "resource": "record", "resource_id": 2, "status": "delete", "data": {"id": 9}},
        ]
        samples[2]["resource"] = "goods"
        with TestClient(self.app) as client:
            broken = client.post(
                WEBHOOK_PATH,
                content=b"not-json",
                headers={"content-type": "application/json"},
            )
            self.assertEqual(broken.status_code, 400, broken.text)
            for sample in samples:
                with self.subTest(sample=sample):
                    response = client.post(WEBHOOK_PATH, json=sample)
                    self.assertEqual(response.status_code, 400, response.text)
        self.assertNotIn("yclients_webhook_events", _tables(self.app))


def _counts(app):
    conn = app.state.store.conn
    return {
        "cases": conn.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"],
        "events": conn.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"],
        "messages": conn.execute("SELECT COUNT(*) AS n FROM messages").fetchone()["n"],
        "webhook_events": conn.execute(
            "SELECT COUNT(*) AS n FROM yclients_webhook_events"
        ).fetchone()["n"],
    }


def _tables(app):
    rows = app.state.store.conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'"
    ).fetchall()
    return {row["name"] for row in rows}
