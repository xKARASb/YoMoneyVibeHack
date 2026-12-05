"""Precheck story through FastAPI and SQLite. Payments use create_payment, not invoices."""

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from ranshe.app import create_app  # noqa: E402
from ranshe.clock import MOSCOW  # noqa: E402
from ranshe.demo import play  # noqa: E402
from ranshe.errors import PrecheckError  # noqa: E402
from ranshe.http import HttpResult  # noqa: E402
from ranshe.interpret import keyword_interpret  # noqa: E402
from ranshe.money import deposit_amount  # noqa: E402
from ranshe.run import main  # noqa: E402
from ranshe.schedule import default_fixture_path  # noqa: E402
from ranshe.yookassa import YooKassaMcpPayments  # noqa: E402

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=MOSCOW)
FIXTURE = default_fixture_path()


def open_app(env=None, now=NOW):
    fd, path = tempfile.mkstemp(prefix="ranshe-test-", suffix=".sqlite")
    os.close(fd)
    app = create_app(path, FIXTURE, now=now, env=env or {})
    return app, path


class StoryTest(unittest.TestCase):
    def tearDown(self):
        app = getattr(self, "app", None)
        path = getattr(self, "db_path", None)
        if app is not None:
            app.state.store.conn.close()
        if path and os.path.exists(path):
            os.remove(path)

    def test_both_businesses_share_the_story(self):
        self.app, self.db_path = open_app()
        with TestClient(self.app) as client:
            reports = play(client, FIXTURE)
        self.assertEqual([item["kind"] for item in reports], ["clinic", "barbershop"])
        for report in reports:
            self.assertEqual(report["deposit_rate"], "5%")
            self.assertNotEqual(report["amount"], "500.00 RUB")
            self.assertGreaterEqual(len(report["pool"]), 3)
            events = report["events"]
            opens = [event for event in events if event["kind"] == "open"]
            replies = [event for event in events if event["kind"] == "client"]
            first_reply = events.index(replies[0])
            self.assertGreaterEqual(len(opens), 3)
            self.assertTrue(all(events.index(event) < first_reply for event in opens))
            self.assertEqual(len([event for event in events if event["kind"] == "payment_link"]), 1)
            self.assertEqual(len([event for event in events if event["kind"] == "payment"]), 1)
            self.assertEqual(report["payment_mode"], "dry-run")
            self.assertEqual(report["paid"], "demo-paid")
            self.assertNotEqual(report["paid"], "succeeded")
            self.assertIn("FAKE-NOT-A-CHARGE", report["link"])
            self.assertNotIn("yookassa.ru", report["link"])
            self.assertIn(report["declined"][0], report["told_slot_gone"])
            self.assertNotIn(report["winner"], report["told_slot_gone"])
            channels = {event["channel"] for event in opens}
            self.assertIn("telegram", channels)
            self.assertTrue(channels & {"sms", "email"})
        rows = sqlite3.connect(self.db_path).execute(
            "SELECT id, deposit_rate FROM businesses ORDER BY rowid"
        ).fetchall()
        self.assertEqual([row[0] for row in rows], ["clinic-svetlaya", "barbershop-ugol"])
        self.assertEqual([row[1] for row in rows], ["0.05", "0.05"])

    def test_clinic_decline_then_pay(self):
        self.app, self.db_path = open_app()
        with TestClient(self.app) as client:
            clinic = play(client, FIXTURE)[0]
            appointments = client.get("/yclients/appointments").json()["appointments"]
        self.assertEqual(clinic["declined"], ["Марина Ковалёва"])
        self.assertEqual(clinic["winner"], "Илья Петров")
        self.assertEqual(clinic["amount"], "340.00 RUB")
        self.assertEqual(
            [event["client_name"] for event in clinic["events"] if event["kind"] == "open"],
            ["Марина Ковалёва", "Илья Петров", "Светлана Орлова"],
        )
        self.assertEqual(clinic["told_slot_gone"], ["Марина Ковалёва", "Светлана Орлова"])
        gone = [event["text"] for event in clinic["events"] if event["kind"] == "slot_gone"]
        self.assertTrue(all("FAKE-NOT-A-CHARGE" not in text for text in gone))
        link = next(event for event in clinic["events"] if event["kind"] == "payment_link")
        self.assertEqual(link["client_name"], "Илья Петров")
        self.assertIn(clinic["link"], link["text"])
        excluded = {item["name"] for item in clinic["excluded"]}
        self.assertIn("Олег Ближний", excluded)
        self.assertIn("Нина Другая", excluded)
        self.assertNotIn("Павел Ершов", [item["client_name"] for item in clinic["pool"]])
        freed = next(item for item in appointments if item["id"] == "apt-clinic-freed")
        self.assertEqual(freed["status"], "cancelled")

    def test_barbershop_same_flow_different_price(self):
        self.app, self.db_path = open_app()
        with TestClient(self.app) as client:
            barber = play(client, FIXTURE)[1]
        self.assertEqual(barber["declined"], ["Артём Сафин"])
        self.assertEqual(barber["winner"], "Лена Григорьева")
        self.assertEqual(barber["amount"], "120.00 RUB")
        self.assertIn("Глеб Никитин", barber["told_slot_gone"])
        excluded = {item["name"] for item in barber["excluded"]}
        self.assertIn("Павел Завтрашний", excluded)
        self.assertIn("Роман Бороды", excluded)

    def test_slot_is_two_hours_out_and_pool_is_much_later(self):
        self.app, self.db_path = open_app()
        with TestClient(self.app) as client:
            clinic = play(client, FIXTURE)[0]
            appointments = client.get("/yclients/appointments").json()["appointments"]
        slot = datetime.fromisoformat(clinic["slot"])
        self.assertEqual(slot - NOW, timedelta(hours=2))
        pool_ids = {item["client_id"] for item in clinic["pool"]}
        for appointment in appointments:
            if appointment["client_id"] in pool_ids and appointment["role"] == "visit":
                start = datetime.fromisoformat(appointment["starts_at"])
                self.assertGreaterEqual(start - slot, timedelta(days=7))

    def test_sms_and_email_open_the_web_chat(self):
        self.app, self.db_path = open_app()
        with TestClient(self.app) as client:
            opened = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={})
            self.assertEqual(opened.status_code, 200, opened.text)
            clinic = opened.json()
            sms = next(event for event in clinic["events"] if event["kind"] == "open" and event["channel"] == "sms")
            email = next(
                event for event in clinic["events"] if event["kind"] == "open" and event["channel"] == "email"
            )
            self.assertIn("/chat/", sms["text"])
            self.assertIn("/chat/", email["text"])
            self.assertIn("веб-чате", sms["text"])
            self.assertNotIn("dry-run.invalid/ranshe/chat", sms["text"])
            self.assertNotEqual(sms["text"], email["text"])
            link = next(part for part in sms["text"].split() if "/chat/" in part)
            sms_path = urlparse(link).path
            page = client.get(sms_path)
            self.assertEqual(page.status_code, 200, page.text)
            self.assertIn("Илья Петров", page.text)
            self.assertIn("веб-чате", page.text)
            posted = client.post(sms_path + "/messages", data={"text": "Беру это время"})
            self.assertEqual(posted.status_code, 200, posted.text)
            self.assertIn("340.00", posted.text)
            self.assertIn("FAKE-NOT-A-CHARGE", posted.text)

    def test_admin_journal_and_payment_callback(self):
        self.app, self.db_path = open_app()
        with TestClient(self.app) as client:
            admin = client.get("/admin")
            self.assertIn("Журнал", admin.text)
            self.assertIn("Отменить запись", admin.text)
            cancelled = client.post(
                "/yclients/appointments/apt-clinic-freed/cancel",
                data={"ok": "1"},
                follow_redirects=False,
            )
            self.assertEqual(cancelled.status_code, 303, cancelled.text)
            case_page = client.get(cancelled.headers["location"])
            self.assertEqual(case_page.status_code, 200)
            self.assertIn("Марина Ковалёва", case_page.text)
            self.assertIn("Илья Петров", case_page.text)
            case_id = cancelled.headers["location"].rsplit("/", 1)[-1]
            case = client.get(f"/cases/{case_id}").json()
            marina = next(item for item in case["dialogues"] if item["client_id"] == "cl-marina")
            ilya = next(item for item in case["dialogues"] if item["client_id"] == "cl-ilya")
            sveta = next(item for item in case["dialogues"] if item["client_id"] == "cl-sveta")
            declined = client.post(
                f"/chat/{marina['id']}/messages",
                data={"text": "Не смогу, оставлю свою запись"},
            )
            self.assertIn("остаётся", declined.text)
            agreed = client.post(f"/chat/{ilya['id']}/messages", json={"text": "Беру это время"})
            self.assertEqual(agreed.status_code, 200, agreed.text)
            second = client.post(f"/chat/{sveta['id']}/messages", json={"text": "Беру это время"})
            self.assertEqual(second.status_code, 200, second.text)
            self.assertNotIn("FAKE-NOT-A-CHARGE", second.json()["reply"])
            self.assertIsNone(second.json()["payment_id"])
            confirmed = client.post(f"/payments/{agreed.json()['payment_id']}/confirm", data={"ok": "1"})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertIn("Илья Петров", confirmed.text)
            journal = client.get("/admin")
            self.assertIn("Илья Петров", journal.text)
            self.assertIn("340.00", client.get(f"/admin/cases/{case_id}").text)
            again = client.post(f"/payments/{agreed.json()['payment_id']}/confirm", json={})
            self.assertEqual(again.status_code, 200, again.text)
            self.assertEqual(again.json()["winner"], "Илья Петров")
            self.assertEqual(again.json()["paid"], "demo-paid")

    def test_deposit_follows_the_business_rate(self):
        self.assertEqual(deposit_amount(Decimal("6800.00"), Decimal("0.05")), Decimal("340.00"))
        self.assertEqual(deposit_amount(Decimal("2400.00"), Decimal("0.05")), Decimal("120.00"))
        self.assertEqual(deposit_amount(Decimal("2000.00"), Decimal("0.10")), Decimal("200.00"))
        self.app, self.db_path = open_app()
        self.app.state.store.conn.execute(
            "UPDATE businesses SET deposit_rate = '0.10' WHERE id = 'clinic-svetlaya'"
        )
        self.app.state.store.conn.commit()
        with TestClient(self.app) as client:
            clinic = play(client, FIXTURE, only={"clinic"})[0]
        self.assertEqual(clinic["amount"], "680.00 RUB")
        self.assertEqual(clinic["deposit_rate"], "10%")

    def test_phrases(self):
        self.assertEqual(keyword_interpret("Не смогу, оставлю свою запись"), "decline")
        self.assertEqual(keyword_interpret("Уже не успею, в следующий раз предложите"), "decline")
        self.assertEqual(keyword_interpret("Беру это время"), "agree")

    def test_command_prints_both_and_does_not_call_network(self):
        stdout = StringIO()
        stderr = StringIO()

        def boom(*args, **kwargs):
            raise AssertionError("network")

        with patch("ranshe.http.urllib_post", boom):
            code = main(argv=[], env={"RANSHE_FIXTURE": str(FIXTURE)}, stdout=stdout, stderr=stderr)
        self.assertEqual(code, 0, stderr.getvalue())
        text = stdout.getvalue()
        self.assertIn("Марина Ковалёва", text)
        self.assertIn("Лена Григорьева", text)
        self.assertIn("340.00 RUB", text)
        self.assertIn("120.00 RUB", text)
        self.assertIn("FAKE-NOT-A-CHARGE", text)
        self.assertNotIn("500.00", text)
        self.assertNotIn("хочу раньше", text.casefold())
        self.assertNotIn("succeeded", text)

    def test_command_process(self):
        env = os.environ.copy()
        for key in (
            "YOOKASSA_MCP_TOKEN",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "OPENAI_API_KEY",
            "LLM_API_KEY",
            "LLM_PROVIDER",
            "GIGACHAT_CREDENTIALS",
        ):
            env.pop(key, None)
        env["PYTHONIOENCODING"] = "utf-8"
        import subprocess

        result = subprocess.run(
            [sys.executable, "-m", "ranshe"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("kind: clinic", result.stdout)
        self.assertIn("kind: barbershop", result.stdout)
        self.assertIn("contact: parallel", result.stdout)

    def test_source_does_not_call_invoice_tools(self):
        text = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "ranshe").glob("*.py"))
        self.assertNotIn("create_invoice", text)
        self.assertNotIn("get_invoice", text)
        self.assertIn("create_payment", text)
        self.assertIn("get_payment", text)

    def test_mcp_create_payment_and_get_payment(self):
        calls = []

        def transport(url, headers, body, timeout):
            payload = json.loads(body)
            calls.append((payload, headers))
            method = payload["method"]
            if method == "notifications/initialized":
                return HttpResult(202, {}, b"")
            if method == "initialize":
                result = {"protocolVersion": "2025-03-26", "capabilities": {}}
            elif method == "tools/list":
                result = {"tools": [{"name": "create_payment"}, {"name": "get_payment"}]}
            elif method == "tools/call":
                name = payload["params"]["name"]
                self.assertIn(name, {"create_payment", "get_payment"})
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "id": "pay-test-1",
                                    "status": "pending",
                                    "amount": {"value": "340.00", "currency": "RUB"},
                                    "confirmation_url": "https://yoomoney.ru/checkout/payments/test",
                                }
                            ),
                        }
                    ]
                }
            else:
                raise AssertionError(method)
            message = {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}
            return HttpResult(200, {"Content-Type": "application/json"}, json.dumps(message).encode())

        gateway = YooKassaMcpPayments(token="secret-token", transport=transport)
        payment = gateway.create_payment(
            business_id="clinic-svetlaya",
            service_name="Первичный приём терапевта",
            price=Decimal("6800.00"),
            rate=Decimal("0.05"),
            amount=Decimal("340.00"),
        )
        self.assertEqual(payment.mcp_calls, ("create_payment", "get_payment"))
        self.assertEqual(payment.amount, Decimal("340.00"))
        self.assertEqual(payment.url, "https://yoomoney.ru/checkout/payments/test")
        tool_calls = [item[0] for item in calls if item[0]["method"] == "tools/call"]
        self.assertEqual(
            [item["params"]["name"] for item in tool_calls],
            ["create_payment", "get_payment"],
        )
        arguments = tool_calls[0]["params"]["arguments"]
        self.assertEqual(arguments["amount"], {"value": "340.00", "currency": "RUB"})
        self.assertNotIn("cart", arguments)
        self.assertNotIn("expires_at", arguments)
        self.assertNotIn("receipt", arguments)
        self.assertEqual(calls[0][1]["Authorization"], "Bearer secret-token")
        read = gateway.get_payment("pay-test-1")
        self.assertEqual(read.status, "pending")
        self.assertEqual(read.amount, Decimal("340.00"))

    def test_mcp_rejects_a_wrong_amount(self):
        def transport(url, headers, body, timeout):
            payload = json.loads(body)
            method = payload["method"]
            if method == "notifications/initialized":
                return HttpResult(202, {}, b"")
            if method == "initialize":
                result = {"protocolVersion": "2025-03-26", "capabilities": {}}
            elif method == "tools/list":
                result = {"tools": [{"name": "create_payment"}, {"name": "get_payment"}]}
            else:
                result = {
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "id": "pay-wrong",
                                    "status": "pending",
                                    "amount": {"value": "500.00", "currency": "RUB"},
                                    "confirmation_url": "https://yoomoney.ru/checkout/payments/wrong",
                                }
                            ),
                        }
                    ]
                }
            message = {"jsonrpc": "2.0", "id": payload.get("id"), "result": result}
            return HttpResult(200, {"Content-Type": "application/json"}, json.dumps(message).encode())

        gateway = YooKassaMcpPayments(token="secret-token", transport=transport)
        with self.assertRaises(PrecheckError) as caught:
            gateway.create_payment(
                business_id="clinic-svetlaya",
                service_name="Первичный приём терапевта",
                price=Decimal("6800.00"),
                rate=Decimal("0.05"),
                amount=Decimal("340.00"),
            )
        self.assertIn("500.00", str(caught.exception))
        self.assertIn("340.00", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
