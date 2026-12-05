"""Pool selection asks GigaChat for ids and ignores anything outside the real set."""

import json
import os
import tempfile
import unittest
from datetime import datetime

from fastapi.testclient import TestClient

from ranshe.app import create_app
from ranshe.clock import MOSCOW
from ranshe.errors import PrecheckError
from ranshe.llm import AssistantMessage

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=MOSCOW)
CLINIC_DECISIONS = [
    {
        "client_id": "cl-oleg",
        "visit_id": "apt-clinic-soon",
        "include": False,
        "reason_code": "too_soon",
    },
    {
        "client_id": "cl-marina",
        "visit_id": "apt-clinic-marina",
        "include": False,
        "reason_code": "outside_time_window",
    },
    {
        "client_id": "cl-ilya",
        "visit_id": "apt-clinic-ilya",
        "include": True,
        "reason_code": "far_visit_same_window",
    },
    {
        "client_id": "cl-sveta",
        "visit_id": "apt-clinic-sveta",
        "include": False,
        "reason_code": "outside_time_window",
    },
]


class FakeCompleter:
    def __init__(self, answer=None, error=None):
        self.answer = answer
        self.error = error
        self.calls = []
        self.model_name = "GigaChat-2"

    def complete(self, messages, functions):
        self.calls.append((messages, functions))
        if self.error is not None:
            raise self.error
        return self.answer


def open_app():
    fd, path = tempfile.mkstemp(prefix="ranshe-pool-", suffix=".sqlite")
    os.close(fd)
    app = create_app(path, now=NOW, env={})
    return app, path


class PoolClassifierTest(unittest.TestCase):
    def tearDown(self):
        app = getattr(self, "app", None)
        path = getattr(self, "path", None)
        if app is not None:
            app.state.store.conn.close()
        if path and os.path.exists(path):
            os.remove(path)

    def test_without_a_model_the_seven_day_rule_invites_the_same_people(self):
        self.app, self.path = open_app()
        self.assertIsNone(self.app.state.pool_completer)
        with TestClient(self.app) as client:
            clinic = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={}).json()
            page = client.get("/admin/cases/" + clinic["case_id"]).text
            barber = client.post("/yclients/appointments/apt-barber-freed/cancel", json={}).json()
        self.assertEqual(clinic["pool_source"], "rule")
        self.assertEqual(
            [item["client_name"] for item in clinic["dialogues"]],
            ["Марина Ковалёва", "Илья Петров", "Светлана Орлова"],
        )
        self.assertEqual(
            [item["client_name"] for item in barber["dialogues"]],
            ["Артём Сафин", "Лена Григорьева", "Глеб Никитин"],
        )
        reasons = {item["client_name"]: item["reason"] for item in clinic["choices"]}
        self.assertEqual(reasons["Олег Ближний"], "запись ближе семи дней")
        self.assertEqual(reasons["Нина Другая"], "другая услуга")
        self.assertEqual(reasons["Марина Ковалёва"], "та же услуга, запись не ближе семи дней")
        self.assertIn("Пул собрал: правило 7 дней.", page)
        self.assertIn("Марина Ковалёва — в пуле, та же услуга, запись не ближе семи дней", page)
        self.assertIn("Олег Ближний — не в пуле, запись ближе семи дней", page)

    def test_model_can_drop_a_near_visit_and_keep_a_far_one_in_the_same_hour(self):
        self.app, self.path = open_app()
        completer = FakeCompleter(
            AssistantMessage("", "select_candidates", {"decisions": CLINIC_DECISIONS})
        )
        self.app.state.pool_completer = completer
        with TestClient(self.app) as client:
            clinic = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={}).json()
            page = client.get("/admin/cases/" + clinic["case_id"]).text
        self.assertEqual(clinic["pool_source"], "GigaChat-2")
        self.assertEqual([item["client_name"] for item in clinic["dialogues"]], ["Илья Петров"])
        self.assertNotIn("Марина Ковалёва", [item["client_name"] for item in clinic["pool"]])
        reasons = {item["client_id"]: item["reason"] for item in clinic["choices"]}
        self.assertEqual(reasons["cl-oleg"], "too_soon")
        self.assertEqual(reasons["cl-marina"], "outside_time_window")
        self.assertEqual(reasons["cl-ilya"], "far_visit_same_window")
        self.assertIn("Илья Петров — в пуле, far_visit_same_window", page)
        self.assertIn("Марина Ковалёва — не в пуле, outside_time_window", page)
        self.assertIn("Олег Ближний — не в пуле, too_soon", page)
        messages, functions = completer.calls[0]
        self.assertEqual(functions[0]["name"], "select_candidates")
        body = json.loads(messages[1]["content"])
        by_id = {item["client_id"]: item for item in body["candidates"]}
        self.assertNotIn("cl-nina", by_id)
        self.assertEqual(by_id["cl-oleg"]["days_earlier"], 2)
        self.assertEqual(by_id["cl-oleg"]["past_reply"], "asked_for_earlier")
        self.assertEqual(by_id["cl-marina"]["preference"], "только вечер")
        self.assertEqual(by_id["cl-marina"]["constraints"][0]["not_before"], "18:00")
        self.assertFalse(by_id["cl-marina"]["same_clock_hour"])
        self.assertTrue(by_id["cl-ilya"]["same_clock_hour"])
        self.assertTrue(by_id["cl-sveta"]["prepaid"])
        raw = messages[1]["content"]
        self.assertNotIn("79000000001", raw)
        self.assertNotIn("marina@example.invalid", raw)

    def test_unknown_id_broken_json_and_a_raised_error_use_the_seven_day_rule(self):
        unknown = [dict(CLINIC_DECISIONS[2], client_id="cl-nobody")]
        cases = [
            FakeCompleter(AssistantMessage("", "select_candidates", {"decisions": unknown})),
            FakeCompleter(AssistantMessage("не функция")),
            FakeCompleter(error=PrecheckError("Модель не завершила ответ.")),
            FakeCompleter(AssistantMessage("", "select_candidates", {"decisions": []})),
        ]
        for completer in cases:
            with self.subTest(completer=completer.answer or completer.error):
                app, path = open_app()
                self.addCleanup(app.state.store.conn.close)
                self.addCleanup(lambda path=path: os.path.exists(path) and os.remove(path))
                app.state.pool_completer = completer
                with TestClient(app) as client:
                    clinic = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={}).json()
                self.assertEqual(clinic["pool_source"], "rule")
                self.assertEqual(
                    [item["client_name"] for item in clinic["dialogues"]],
                    ["Марина Ковалёва", "Илья Петров", "Светлана Орлова"],
                )
                reasons = {item["client_id"]: item["reason"] for item in clinic["choices"]}
                self.assertEqual(reasons["cl-marina"], "та же услуга, запись не ближе семи дней")
                self.assertNotIn("far_visit_same_window", reasons.values())
