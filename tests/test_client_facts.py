"""Seeded client facts stay out of the invite rule and are readable from both stores."""

import os
import tempfile
import unittest
from datetime import datetime
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

from ranshe.app import create_app
from ranshe.clock import MOSCOW
from ranshe.facts import load_local_visits
from ranshe.http import HttpResult
from ranshe.yclients_api import CompanyMap, YClientsClient
from ranshe.yclients_bridge import YClientsAccess
from ranshe.yclients_emulator import DEMO_PARTNER, DEMO_USER, create_emulator

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=MOSCOW)
BASE = "http://emulator.test"


class ClientFactsTest(unittest.TestCase):
    def test_sqlite_facts_do_not_change_who_is_invited(self):
        fd, path = tempfile.mkstemp(prefix="ranshe-facts-", suffix=".sqlite")
        os.close(fd)
        app = create_app(path, now=NOW, env={})
        self.addCleanup(app.state.store.conn.close)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        conn = app.state.store.conn
        marina = conn.execute(
            "SELECT * FROM client_facts WHERE business_id = ? AND client_id = ?",
            ("clinic-svetlaya", "cl-marina"),
        ).fetchone()
        oleg = conn.execute(
            "SELECT * FROM client_facts WHERE business_id = ? AND client_id = ?",
            ("clinic-svetlaya", "cl-oleg"),
        ).fetchone()
        self.assertEqual(marina["time_not_before"], "18:00")
        self.assertEqual(marina["time_not_after"], "21:00")
        self.assertEqual(marina["preference"], "только вечер")
        self.assertEqual(marina["past_reply"], "declined_early_hour")
        self.assertEqual(oleg["past_reply"], "asked_for_earlier")
        self.assertEqual(
            conn.execute("SELECT prepaid FROM appointments WHERE id = 'apt-clinic-sveta'").fetchone()["prepaid"],
            1,
        )
        self.assertEqual(
            conn.execute("SELECT prepaid FROM appointments WHERE id = 'apt-barber-gleb'").fetchone()["prepaid"],
            1,
        )
        slot = datetime.fromisoformat(
            conn.execute("SELECT starts_at FROM appointments WHERE id = 'apt-clinic-freed'").fetchone()["starts_at"]
        )
        visits = {item["visit_id"]: item for item in load_local_visits(conn, "clinic-svetlaya", "apt-clinic-freed", slot)}
        self.assertEqual(visits["apt-clinic-soon"]["days_earlier"], 2)
        self.assertEqual(visits["apt-clinic-soon"]["hours_earlier"], 48)
        self.assertEqual(visits["apt-clinic-soon"]["preference"], "любое утро раньше")
        self.assertTrue(visits["apt-clinic-ilya"]["same_clock_hour"])
        self.assertFalse(visits["apt-clinic-marina"]["same_clock_hour"])
        self.assertEqual(visits["apt-clinic-marina"]["days_earlier"], 21)
        self.assertEqual(visits["apt-clinic-marina"]["hours_earlier"], 509)
        self.assertTrue(visits["apt-clinic-sveta"]["prepaid"])
        self.assertFalse(visits["apt-clinic-marina"]["prepaid"])
        barber_slot = datetime.fromisoformat(
            conn.execute("SELECT starts_at FROM appointments WHERE id = 'apt-barber-freed'").fetchone()["starts_at"]
        )
        barber = {
            item["client_id"]: item
            for item in load_local_visits(conn, "barbershop-ugol", "apt-barber-freed", barber_slot)
        }
        self.assertEqual(barber["cl-zavtra"]["days_earlier"], 2)
        self.assertEqual(barber["cl-artem"]["time_not_before"], "19:00")
        self.assertEqual(barber["cl-artem"]["past_reply"], "declined_early_hour")
        self.assertEqual(barber["cl-lena"]["past_reply"], "accepted_earlier")
        self.assertTrue(barber["cl-gleb"]["prepaid"])
        with TestClient(app) as client:
            clinic = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={}).json()
            barbershop = client.post("/yclients/appointments/apt-barber-freed/cancel", json={}).json()
        self.assertEqual(
            [item["client_name"] for item in clinic["dialogues"]],
            ["Марина Ковалёва", "Илья Петров", "Светлана Орлова"],
        )
        self.assertEqual(
            [item["client_name"] for item in barbershop["dialogues"]],
            ["Артём Сафин", "Лена Григорьева", "Глеб Никитин"],
        )
        self.assertEqual(
            {item["name"] for item in clinic["excluded"]},
            {"Олег Ближний", "Нина Другая"},
        )

    def test_emulator_and_pool_visits_return_the_same_facts(self):
        fd, path = tempfile.mkstemp(prefix="ranshe-emu-", suffix=".sqlite")
        os.close(fd)
        app_fd, app_path = tempfile.mkstemp(prefix="ranshe-app-", suffix=".sqlite")
        os.close(app_fd)
        emulator = create_emulator(path, now=NOW)
        app = create_app(app_path, now=NOW, env={})
        self.addCleanup(app.state.store.conn.close)
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        self.addCleanup(lambda: os.path.exists(app_path) and os.remove(app_path))
        with TestClient(emulator) as emu:
            def transport(method, url, headers, body):
                split = urlsplit(url)
                target = split.path + (f"?{split.query}" if split.query else "")
                response = emu.request(method, target, headers=dict(headers), content=body)
                return HttpResult(response.status_code, {}, response.content)

            client = YClientsClient(
                base_url=BASE,
                partner_token=DEMO_PARTNER,
                user_token=DEMO_USER,
                companies=CompanyMap(997441, {"clinic-svetlaya": 997441, "barbershop-ugol": 88001}),
                transport=transport,
            )
            marina = client.get_client(997441, 18)
            codes = {item["code"]: item["value"] for item in marina["data"]["custom_fields"]}
            self.assertEqual(codes["time_not_before"], "18:00")
            self.assertEqual(codes["preference"], "только вечер")
            self.assertEqual(codes["past_reply"], "declined_early_hour")
            self.assertIn("только вечер", marina["data"]["comment"])
            self.assertIn("18:00-21:00", marina["data"]["comment"])
            records = client.list_records(997441, count=50)
            by_api = {item["api_id"]: item for item in records["data"]}
            self.assertTrue(by_api["apt-clinic-sveta"]["prepaid"])
            self.assertTrue(by_api["apt-clinic-sveta"]["prepaid_confirmed"])
            self.assertFalse(by_api["apt-clinic-marina"]["prepaid"])
            self.assertEqual(
                {item["code"]: item["value"] for item in by_api["apt-clinic-marina"]["client"]["custom_fields"]}["past_reply"],
                "declined_early_hour",
            )
            slot = datetime.fromisoformat(
                app.state.store.conn.execute(
                    "SELECT starts_at FROM appointments WHERE id = 'apt-clinic-freed'"
                ).fetchone()["starts_at"]
            )
            with app.state.store.lock:
                visits = YClientsAccess(client).pool_visits(
                    app.state.store.conn, "clinic-svetlaya", "apt-clinic-freed", slot
                )
        by_client = {item["client_id"]: item for item in visits}
        self.assertEqual(by_client["cl-oleg"]["days_earlier"], 2)
        self.assertEqual(by_client["cl-oleg"]["past_reply"], "asked_for_earlier")
        self.assertEqual(by_client["cl-marina"]["time_not_before"], "18:00")
        self.assertEqual(by_client["cl-marina"]["hours_earlier"], 509)
        self.assertFalse(by_client["cl-marina"]["same_clock_hour"])
        self.assertTrue(by_client["cl-ilya"]["same_clock_hour"])
        self.assertTrue(by_client["cl-sveta"]["prepaid"])
        self.assertEqual(by_client["cl-sveta"]["time_not_after"], "12:00")
