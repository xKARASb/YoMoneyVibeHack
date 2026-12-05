"""Payment reconcile and failure cases.

The HTTP stories use the dry-run payment interface. Nothing here calls the
YooKassa MCP server or reads YOOKASSA_MCP_TOKEN. A few cases stand in for
get_payment with an in-memory object that returns pending, then succeeded.
"""

import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from ranshe.app import create_app  # noqa: E402
from ranshe.clock import MOSCOW  # noqa: E402
from ranshe.errors import PrecheckError  # noqa: E402
from ranshe.rebook import REASON_MISMATCH, REASON_TAKEN, reconcile_action  # noqa: E402
from ranshe.schedule import default_fixture_path  # noqa: E402
from ranshe.yookassa import DryRunPayments, Payment, _shop_id  # noqa: E402

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=MOSCOW)
FIXTURE = default_fixture_path()
SHOP = "100501"
LINK = "https://yoomoney.ru/checkout/payments/test"


class Clock:
    def __init__(self, moment):
        self.moment = moment

    def __call__(self):
        return self.moment


class Spy(DryRunPayments):
    def __init__(self):
        self.creates = 0
        self.reads = 0

    def create_payment(self, **kwargs):
        self.creates += 1
        return super().create_payment(**kwargs)

    def get_payment(self, payment_id):
        self.reads += 1
        return super().get_payment(payment_id)


class Scripted:
    """In-memory stand-in. create stays pending; get_payment is whatever the test sets."""

    mode = "yookassa-mcp"

    def __init__(self, *, status, amount, currency="RUB", shop=None, url=LINK):
        self.status = status
        self.amount = amount
        self.currency = currency
        self.shop = shop
        self.url = url
        self.creates = 0
        self.reads = 0

    def create_payment(self, **kwargs):
        self.creates += 1
        return Payment(
            amount=kwargs["amount"],
            currency="RUB",
            url=self.url,
            mode=self.mode,
            payment_id="yk-test-1",
            status="pending",
            mcp_calls=("create_payment",),
            shop_id=self.shop,
        )

    def get_payment(self, payment_id):
        self.reads += 1
        self.last_id = payment_id
        return Payment(
            amount=self.amount,
            currency=self.currency,
            url=self.url,
            mode=self.mode,
            payment_id=payment_id,
            status=self.status,
            mcp_calls=("get_payment",),
            shop_id=self.shop,
        )


def open_app(env=None, now=NOW, clock=None):
    fd, path = tempfile.mkstemp(prefix="ranshe-rebook-", suffix=".sqlite")
    os.close(fd)
    app = create_app(path, FIXTURE, now=now, env=env if env is not None else {}, clock=clock)
    return app, path


def appointments(client):
    rows = client.get("/yclients/appointments").json()["appointments"]
    return {row["id"]: row for row in rows}


class ReconcileDecisionTest(unittest.TestCase):
    def test_web_payment_demo_uses_separate_slots_and_one_pending_link(self):
        app, db_path = open_app(env={
            "YOOKASSA_MCP_URL": "https://mcp.yookassa.ru/hackathon",
            "YOOKASSA_MCP_TOKEN": "test-token", "YOOKASSA_SHOP_ID": SHOP,
        }, clock=Clock(NOW))
        self.addCleanup(os.remove, db_path)
        self.addCleanup(app.state.store.conn.close)
        app.state.gateway = Scripted(status="pending", amount=Decimal("340"), shop=SHOP)
        app.state.yclients = object()  # Test cases never touch the external schedule.
        with TestClient(app) as client:
            self.assertIn("Начать тест оплаты", client.get("/admin").text)
            first, second = (client.post("/admin/test-payment", follow_redirects=False)
                             for _ in range(2))
            self.assertEqual(first.status_code, 303)
            chat = first.headers["location"]
            self.assertNotEqual(chat, second.headers["location"])
            message = client.post(chat + "/messages", json={"text": "Беру это время"}).json()
            self.assertEqual(message["confirmation_url"], LINK)
            self.assertIn(f'href="{LINK}"', client.get(chat).text)
            again = client.post(chat + "/messages", json={"text": "Беру это время"}).json()
            self.assertEqual(again["payment_id"], message["payment_id"])
            def report():
                return client.post(chat + "/messages", json={"text": "Я всё оплатила!"}).json()
            self.assertIn("пока не подтвердила", report()["reply"])
            app.state.gateway.status = "succeeded"
            self.assertIn("Запись перенесена", report()["reply"])
            self.assertIn("Оплата подтверждена", report()["reply"])
            self.assertEqual(appointments(client)["apt-clinic-freed"]["status"], "booked")

    def test_payment_demo_requires_hackathon_configuration(self):
        app, db_path = open_app(env={"YOOKASSA_MCP_TOKEN": "fake"})
        self.addCleanup(os.remove, db_path)
        self.addCleanup(app.state.store.conn.close)
        with TestClient(app) as client:
            self.assertNotIn("Начать тест оплаты", client.get("/admin").text)
            self.assertEqual(client.post("/admin/test-payment").status_code, 404)

    def test_pending_waits_and_only_succeeded_rebooks(self):
        common = dict(
            amount=Decimal("340.00"),
            currency="RUB",
            deposit=Decimal("340.00"),
            stored=Decimal("340.00"),
            remote_shop=None,
            expected_shop=SHOP,
            remote_url=LINK,
            stored_url=LINK,
        )
        self.assertEqual(reconcile_action(status="pending", **common), "wait")
        self.assertEqual(reconcile_action(status="waiting_for_capture", **common), "wait")
        self.assertEqual(reconcile_action(status="succeeded", **common), "rebook")
        self.assertEqual(
            reconcile_action(status="succeeded", **{**common, "amount": Decimal("500.00")}),
            "refund",
        )
        self.assertEqual(reconcile_action(status="succeeded", **{**common, "currency": "USD"}), "refund")
        self.assertEqual(
            reconcile_action(status="succeeded", **{**common, "remote_shop": "other-shop"}),
            "refund",
        )
        self.assertEqual(
            reconcile_action(status="succeeded", **{**common, "expected_shop": ""}),
            "refund",
        )
        self.assertEqual(reconcile_action(status="canceled", **common), "reject")
        self.assertEqual(_shop_id({"recipient": {"account_id": SHOP, "gateway_id": "9"}}), SHOP)

    def test_shop_id_comes_from_env_without_a_token(self):
        self.app, self.db_path = open_app(env={"YOOKASSA_SHOP_ID": SHOP})
        self.addCleanup(lambda: os.path.exists(self.db_path) and os.remove(self.db_path))
        self.addCleanup(self.app.state.store.conn.close)
        self.assertEqual(self.app.state.gateway.mode, "dry-run")
        self.assertEqual(self.app.state.shop_id, SHOP)
        self.assertNotIn("YOOKASSA_MCP_TOKEN", self.app.state.env)


class DryRunFailureTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock(NOW)
        self.app, self.db_path = open_app(clock=self.clock)
        self.spy = Spy()
        self.app.state.gateway = self.spy

    def tearDown(self):
        self.app.state.store.conn.close()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def _open(self, client, appointment_id="apt-clinic-freed"):
        opened = client.post(f"/yclients/appointments/{appointment_id}/cancel", json={})
        self.assertEqual(opened.status_code, 200, opened.text)
        body = opened.json()
        dialogues = {item["client_id"]: item for item in body["dialogues"]}
        return body, dialogues

    def test_dry_run_confirm_is_demo_and_does_not_move_the_visit(self):
        with TestClient(self.app) as client:
            body, dialogues = self._open(client)
            before = appointments(client)
            agreed = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            self.assertEqual(agreed.status_code, 200, agreed.text)
            self.assertIn("FAKE-NOT-A-CHARGE", agreed.json()["confirmation_url"])
            held = appointments(client)
            self.assertEqual(held["apt-clinic-ilya"]["starts_at"], before["apt-clinic-ilya"]["starts_at"])
            self.assertEqual(held["apt-clinic-freed"]["status"], "cancelled")
            case = client.get(f"/cases/{body['case_id']}").json()
            self.assertIsNone(case["winner"])
            self.assertEqual(case["paid"], "pending")
            self.assertNotEqual(case["paid"], "succeeded")
            confirmed = client.post(f"/payments/{agreed.json()['payment_id']}/confirm", json={})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            done = confirmed.json()
            self.assertEqual(done["paid"], "demo-paid")
            self.assertNotEqual(done["paid"], "succeeded")
            self.assertEqual(done["winner"], "Илья Петров")
            after = appointments(client)
            self.assertEqual(after["apt-clinic-ilya"]["starts_at"], before["apt-clinic-ilya"]["starts_at"])
            self.assertEqual(after["apt-clinic-ilya"]["status"], "booked")
            self.assertEqual(after["apt-clinic-freed"]["status"], "cancelled")
            self.assertEqual(self.spy.reads, 0)
            self.assertEqual(done["refunds"], [])

    def test_silence_expires_the_offer(self):
        with TestClient(self.app) as client:
            body, _dialogues = self._open(client)
            early = client.post(f"/cases/{body['case_id']}/expire", json={})
            self.assertEqual(early.status_code, 409, early.text)
            self.clock.moment = NOW + timedelta(minutes=16)
            expired = client.post(f"/cases/{body['case_id']}/expire", json={})
            self.assertEqual(expired.status_code, 200, expired.text)
            payload = expired.json()
            self.assertEqual(payload["status"], "expired")
            self.assertIsNone(payload["winner"])
            self.assertIsNone(payload["paid"])
            self.assertGreaterEqual(sum(event["kind"] == "silence" for event in payload["events"]), 1)
            again = client.post(f"/cases/{body['case_id']}/expire", json={})
            self.assertEqual(
                sum(event["kind"] == "silence" for event in again.json()["events"]),
                sum(event["kind"] == "silence" for event in payload["events"]),
            )
            rows = appointments(client)
            self.assertEqual(rows["apt-clinic-freed"]["status"], "cancelled")
            self.assertEqual(rows["apt-clinic-ilya"]["status"], "booked")
            self.assertEqual(self.spy.creates, 0)

    def test_agree_after_expiry_does_not_create_a_payment(self):
        with TestClient(self.app) as client:
            _body, dialogues = self._open(client)
            self.clock.moment = NOW + timedelta(minutes=16)
            agreed = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            self.assertEqual(agreed.status_code, 200, agreed.text)
            self.assertIsNone(agreed.json()["payment_id"])
            self.assertNotIn("http", agreed.json()["reply"])
            self.assertIn("не держим", agreed.json()["reply"])
            self.assertEqual(self.spy.creates, 0)
            rows = appointments(client)
            self.assertEqual(rows["apt-clinic-ilya"]["status"], "booked")

    def test_second_client_after_a_winner_gets_no_payment(self):
        with TestClient(self.app) as client:
            _body, dialogues = self._open(client)
            agreed = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            client.post(f"/payments/{agreed.json()['payment_id']}/confirm", json={})
            second = client.post(
                f"/chat/{dialogues['cl-sveta']['id']}/messages",
                json={"text": "Беру это время"},
            )
            self.assertEqual(second.status_code, 200, second.text)
            self.assertIsNone(second.json()["payment_id"])
            self.assertIn("уже занято", second.json()["reply"])
            self.assertNotIn("FAKE-NOT-A-CHARGE", second.json()["reply"])
            count = self.app.state.store.conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"]
            self.assertEqual(count, 1)
            self.assertEqual(self.spy.creates, 1)

    def test_repeated_pay_link_does_not_create_a_second_payment(self):
        with TestClient(self.app) as client:
            _body, dialogues = self._open(client)
            first = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            second = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            self.assertEqual(first.json()["payment_id"], second.json()["payment_id"])
            self.assertEqual(first.json()["confirmation_url"], second.json()["confirmation_url"])
            self.assertEqual(self.spy.creates, 1)
            count = self.app.state.store.conn.execute("SELECT COUNT(*) AS n FROM payments").fetchone()["n"]
            self.assertEqual(count, 1)

    def test_lost_create_response_does_not_create_another_payment(self):
        with TestClient(self.app) as client:
            body, dialogues = self._open(client)
            agreed = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            payment_id = agreed.json()["payment_id"]
            self.app.state.store.conn.execute(
                "UPDATE payments SET status = 'creating', confirmation_url = NULL, external_id = NULL WHERE id = ?",
                (payment_id,),
            )
            self.app.state.store.conn.commit()
            again = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            self.assertEqual(again.status_code, 200, again.text)
            self.assertNotIn("http", again.json()["reply"])
            self.assertEqual(self.spy.creates, 1)
            case = client.get(f"/cases/{body['case_id']}").json()
            self.assertEqual(case["status"], "review")
            self.assertIsNone(case["winner"])
            self.assertEqual(appointments(client)["apt-clinic-freed"]["status"], "cancelled")

    def test_repeated_cancel_is_one_case(self):
        with TestClient(self.app) as client:
            first = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={})
            second = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={})
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(second.status_code, 409, second.text)
            count = self.app.state.store.conn.execute("SELECT COUNT(*) AS n FROM cases").fetchone()["n"]
            self.assertEqual(count, 1)

    def test_slot_taken_externally_then_dry_run_confirm_does_not_win(self):
        with TestClient(self.app) as client:
            _body, dialogues = self._open(client)
            agreed = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            before = appointments(client)["apt-clinic-ilya"]["starts_at"]
            taken = client.post("/yclients/appointments/apt-clinic-freed/taken", json={})
            self.assertEqual(taken.status_code, 200, taken.text)
            again = client.post("/yclients/appointments/apt-clinic-freed/taken", json={})
            self.assertEqual(again.json()["status"], "taken")
            confirmed = client.post(f"/payments/{agreed.json()['payment_id']}/confirm", json={})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            payload = confirmed.json()
            self.assertIsNone(payload["winner"])
            self.assertNotEqual(payload["paid"], "succeeded")
            self.assertNotEqual(payload["paid"], "demo-paid")
            self.assertEqual(payload["refunds"], [])
            rows = appointments(client)
            self.assertEqual(rows["apt-clinic-freed"]["status"], "taken")
            self.assertEqual(rows["apt-clinic-ilya"]["starts_at"], before)
            self.assertEqual(rows["apt-clinic-ilya"]["status"], "booked")
            repeat = client.post(f"/payments/{agreed.json()['payment_id']}/confirm", json={})
            self.assertEqual(repeat.status_code, 200, repeat.text)
            self.assertEqual(repeat.json()["refunds"], [])

    def test_create_failure_goes_to_review_and_does_not_take_the_slot(self):
        class Refuse:
            mode = "yookassa-mcp"

            def __init__(self):
                self.creates = 0

            def create_payment(self, **kwargs):
                self.creates += 1
                raise PrecheckError("invalid_request / Receipt is missing or illegal")

            def get_payment(self, payment_id):
                raise AssertionError("get_payment")

        refuse = Refuse()
        self.app.state.gateway = refuse
        with TestClient(self.app) as client:
            body, dialogues = self._open(client)
            before = appointments(client)["apt-clinic-ilya"]["starts_at"]
            agreed = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            self.assertEqual(agreed.status_code, 200, agreed.text)
            self.assertIsNone(agreed.json()["confirmation_url"])
            self.assertNotIn("http", agreed.json()["reply"])
            self.assertNotIn("Receipt", agreed.json()["reply"])
            again = client.post(
                f"/chat/{dialogues['cl-ilya']['id']}/messages",
                json={"text": "Беру это время"},
            )
            self.assertNotIn("http", again.json()["reply"])
            self.assertEqual(refuse.creates, 1)
            case = client.get(f"/cases/{body['case_id']}").json()
            self.assertEqual(case["status"], "review")
            self.assertIsNone(case["winner"])
            self.assertEqual(case["refunds"], [])
            rows = appointments(client)
            self.assertEqual(rows["apt-clinic-freed"]["status"], "cancelled")
            self.assertEqual(rows["apt-clinic-ilya"]["starts_at"], before)
            page = client.get(f"/admin/cases/{body['case_id']}")
            self.assertIn("разбор", page.text)
            self.assertIn("Receipt is missing", page.text)
            self.assertIn("разбор", client.get("/admin").text)


class ScriptedReconcileTest(unittest.TestCase):
    def setUp(self):
        self.app, self.db_path = open_app(env={"YOOKASSA_SHOP_ID": SHOP})
        self.assertEqual(self.app.state.gateway.mode, "dry-run")

    def tearDown(self):
        self.app.state.store.conn.close()
        if os.path.exists(self.db_path):
            os.remove(self.db_path)

    def _agree(self, client, appointment_id, client_id):
        opened = client.post(f"/yclients/appointments/{appointment_id}/cancel", json={})
        self.assertEqual(opened.status_code, 200, opened.text)
        body = opened.json()
        amount = Decimal(body["amount"].split()[0])
        dialogue = next(item for item in body["dialogues"] if item["client_id"] == client_id)
        agreed = client.post(f"/chat/{dialogue['id']}/messages", json={"text": "Беру это время"})
        self.assertEqual(agreed.status_code, 200, agreed.text)
        self.assertIn(LINK, agreed.json()["confirmation_url"])
        return body, amount, agreed.json(), dialogue

    def test_pending_waits_and_succeeded_rebooks_both_businesses(self):
        cases = (
            ("apt-clinic-freed", "cl-ilya", "apt-clinic-ilya", "Ольга Белова", "cl-sveta"),
            ("apt-barber-freed", "cl-lena", "apt-barber-lena", "Кирилл Орлов", "cl-gleb"),
        )
        with TestClient(self.app) as client:
            for appointment_id, client_id, visit_id, specialist, other_id in cases:
                gateway = Scripted(status="pending", amount=Decimal("0.00"))
                self.app.state.gateway = gateway
                body, amount, agreed, dialogue = self._agree(client, appointment_id, client_id)
                gateway.amount = amount
                before = appointments(client)
                waiting = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
                self.assertEqual(waiting.status_code, 200, waiting.text)
                self.assertEqual(waiting.json()["paid"], "pending")
                self.assertIsNone(waiting.json()["winner"])
                self.assertEqual(waiting.json()["refunds"], [])
                held = appointments(client)
                self.assertEqual(held[visit_id]["starts_at"], before[visit_id]["starts_at"])
                self.assertEqual(held[appointment_id]["status"], "cancelled")
                self.assertIn("Слот не занят", client.get(f"/admin/cases/{body['case_id']}").text)
                gateway.status = "succeeded"
                moved = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
                self.assertEqual(moved.status_code, 200, moved.text)
                self.assertEqual(moved.json()["paid"], "succeeded")
                self.assertEqual(moved.json()["refunds"], [])
                after = appointments(client)
                self.assertEqual(after[appointment_id]["status"], "rebooked")
                self.assertEqual(after[visit_id]["starts_at"], before[appointment_id]["starts_at"])
                self.assertEqual(after[visit_id]["specialist"], specialist)
                self.assertEqual(after[visit_id]["status"], "booked")
                self.assertNotEqual(after[visit_id]["starts_at"], before[visit_id]["starts_at"])
                other = next(item for item in body["dialogues"] if item["client_id"] == other_id)
                late = client.post(f"/chat/{other['id']}/messages", json={"text": "Беру это время"})
                self.assertIsNone(late.json()["payment_id"])
                self.assertIn("уже занято", late.json()["reply"])
                repeat = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
                self.assertEqual(repeat.json()["paid"], "succeeded")
                self.assertEqual(gateway.creates, 1)
                self.assertEqual(gateway.reads, 2)
                self.assertEqual(gateway.last_id, "yk-test-1")

    def test_mismatch_and_late_money_open_one_refund(self):
        with TestClient(self.app) as client:
            gateway = Scripted(status="succeeded", amount=Decimal("500.00"), shop=SHOP)
            self.app.state.gateway = gateway
            _body, amount, agreed, _dialogue = self._agree(client, "apt-clinic-freed", "cl-ilya")
            self.assertNotEqual(amount, Decimal("500.00"))
            before = appointments(client)["apt-clinic-ilya"]["starts_at"]
            confirmed = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            payload = confirmed.json()
            self.assertIsNone(payload["winner"])
            self.assertEqual(payload["paid"], "refund-due")
            self.assertNotEqual(payload["paid"], "succeeded")
            self.assertEqual(len(payload["refunds"]), 1)
            self.assertIn(REASON_MISMATCH, payload["refunds"][0]["reason"])
            self.assertEqual(appointments(client)["apt-clinic-freed"]["status"], "cancelled")
            self.assertEqual(appointments(client)["apt-clinic-ilya"]["starts_at"], before)
            again = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
            self.assertEqual(len(again.json()["refunds"]), 1)
            admin = client.get("/admin")
            self.assertIn("Случаи возврата", admin.text)
            self.assertIn(agreed["payment_id"], admin.text)
            self.assertIn("Перенос не записан", admin.text)
            self.assertNotIn("create_refund", admin.text)

    def test_wrong_currency_and_shop_do_not_rebook(self):
        variants = (
            ("apt-clinic-freed", "cl-ilya", "apt-clinic-ilya", "USD", SHOP),
            ("apt-barber-freed", "cl-lena", "apt-barber-lena", "RUB", "other-shop"),
        )
        with TestClient(self.app) as client:
            for appointment_id, client_id, visit_id, currency, shop in variants:
                gateway = Scripted(
                    status="succeeded",
                    amount=Decimal("1.00"),
                    currency=currency,
                    shop=shop,
                )
                self.app.state.gateway = gateway
                _body, amount, agreed, _dialogue = self._agree(client, appointment_id, client_id)
                gateway.amount = amount
                before = appointments(client)[visit_id]["starts_at"]
                confirmed = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
                self.assertEqual(confirmed.status_code, 200, confirmed.text)
                self.assertEqual(len(confirmed.json()["refunds"]), 1)
                self.assertIsNone(confirmed.json()["winner"])
                self.assertEqual(appointments(client)[appointment_id]["status"], "cancelled")
                self.assertEqual(appointments(client)[visit_id]["starts_at"], before)

    def test_late_succeeded_payment_after_the_slot_is_taken_opens_one_refund(self):
        with TestClient(self.app) as client:
            gateway = Scripted(status="succeeded", amount=Decimal("1.00"), shop=None)
            self.app.state.gateway = gateway
            _body, amount, agreed, _dialogue = self._agree(client, "apt-clinic-freed", "cl-ilya")
            gateway.amount = amount
            before = appointments(client)["apt-clinic-ilya"]["starts_at"]
            client.post("/yclients/appointments/apt-clinic-freed/taken", json={})
            confirmed = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            payload = confirmed.json()
            self.assertEqual(len(payload["refunds"]), 1)
            self.assertIn(REASON_TAKEN, payload["refunds"][0]["reason"])
            self.assertIsNone(payload["winner"])
            self.assertNotEqual(payload["paid"], "succeeded")
            rows = appointments(client)
            self.assertEqual(rows["apt-clinic-freed"]["status"], "taken")
            self.assertEqual(rows["apt-clinic-ilya"]["starts_at"], before)
            self.assertEqual(rows["apt-clinic-ilya"]["status"], "booked")
            again = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
            self.assertEqual(len(again.json()["refunds"]), 1)
            self.assertIn(agreed["payment_id"], client.get("/admin").text)

    def test_late_succeeded_payment_after_expiry_opens_one_refund(self):
        clock = Clock(NOW)
        self.app.state.clock = clock
        with TestClient(self.app) as client:
            gateway = Scripted(status="pending", amount=Decimal("1.00"), shop=None)
            self.app.state.gateway = gateway
            _body, amount, agreed, _dialogue = self._agree(client, "apt-clinic-freed", "cl-ilya")
            gateway.amount = amount
            gateway.status = "succeeded"
            before = appointments(client)["apt-clinic-ilya"]["starts_at"]
            clock.moment = NOW + timedelta(minutes=16)
            confirmed = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertEqual(len(confirmed.json()["refunds"]), 1)
            self.assertIsNone(confirmed.json()["winner"])
            rows = appointments(client)
            self.assertEqual(rows["apt-clinic-freed"]["status"], "cancelled")
            self.assertEqual(rows["apt-clinic-ilya"]["starts_at"], before)

    def test_a_failed_move_rolls_back_both_appointment_writes(self):
        with TestClient(self.app) as client:
            gateway = Scripted(status="succeeded", amount=Decimal("1.00"), shop=None)
            self.app.state.gateway = gateway
            _body, amount, agreed, _dialogue = self._agree(client, "apt-clinic-freed", "cl-ilya")
            gateway.amount = amount
            before = appointments(client)
            self.app.state.store.conn.execute(
                """
                CREATE TRIGGER abort_move
                BEFORE UPDATE OF starts_at ON appointments
                WHEN NEW.id = 'apt-clinic-ilya'
                BEGIN
                    SELECT RAISE(ABORT, 'stop');
                END
                """
            )
            self.app.state.store.conn.commit()
            confirmed = client.post(f"/payments/{agreed['payment_id']}/confirm", json={})
            self.assertEqual(confirmed.status_code, 200, confirmed.text)
            self.assertEqual(len(confirmed.json()["refunds"]), 1)
            self.assertIsNone(confirmed.json()["winner"])
            rows = appointments(client)
            self.assertEqual(rows["apt-clinic-freed"]["status"], "cancelled")
            self.assertEqual(rows["apt-clinic-ilya"]["starts_at"], before["apt-clinic-ilya"]["starts_at"])
            self.assertEqual(rows["apt-clinic-ilya"]["status"], "booked")


class SourceGuardTest(unittest.TestCase):
    def test_package_does_not_name_a_refund_tool_or_a_token(self):
        text = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "ranshe").glob("*.py"))
        self.assertNotIn("create_refund", text)
        self.assertNotIn("refund_payment", text)
        self.assertIn("YOOKASSA_MCP_TOKEN", text)
        self.assertIn("YOOKASSA_SHOP_ID", text)


if __name__ == "__main__":
    unittest.main()
