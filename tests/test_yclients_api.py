"""YCLIENTS client, emulator, and the cancel → rebook path.

The client is checked against the documented paths and headers. The emulator
is checked against those same shapes. The flow test cancels a record on the
emulator page, lets the webhook open a case, and moves the visit through the
API after a reconciled payment. Dialogue classification stays the reply reader.

    python -m unittest tests.test_yclients_api
"""

import json
import re
import socket
import tempfile
import threading
import time
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import httpx
import uvicorn
from fastapi.testclient import TestClient

from ranshe.app import create_app
from ranshe.clock import MOSCOW
from ranshe.errors import PrecheckError
from ranshe.http import HttpResult
from ranshe.schedule import default_fixture_path
from ranshe.yclients_api import ACCEPT, YClientsClient
from ranshe.yclients_emulator import (
    COMPANY_IDS,
    DEMO_LOGIN,
    DEMO_PARTNER,
    DEMO_PASSWORD,
    DEMO_USER,
    RECORD_IDS,
    create_emulator,
)
from ranshe.yclients_webhook import parse_record_webhook
from ranshe.yookassa import Payment

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=MOSCOW)
FIXTURE = default_fixture_path()
SHOP = "100501"
LINK = "https://yoomoney.ru/checkout/payments/test"
CLINIC = COMPANY_IDS["clinic-svetlaya"]
BARBER = COMPANY_IDS["barbershop-ugol"]


def _headers(*, user=True, accept=True):
    token = f"Bearer {DEMO_PARTNER}"
    if user:
        token = f"{token}, User {DEMO_USER}"
    headers = {"Content-Type": "application/json", "Authorization": token}
    if accept:
        headers["Accept"] = ACCEPT
    return headers


class Scripted:
    mode = "yookassa-mcp"

    def __init__(self):
        self.status = "pending"
        self.amount = Decimal("340.00")

    def create_payment(self, **kwargs):
        return Payment(
            amount=kwargs["amount"],
            currency="RUB",
            url=LINK,
            mode=self.mode,
            payment_id="yk-test-1",
            status="pending",
            mcp_calls=("create_payment",),
            shop_id=SHOP,
        )

    def get_payment(self, payment_id):
        return Payment(
            amount=self.amount,
            currency="RUB",
            url=LINK,
            mode=self.mode,
            payment_id=payment_id,
            status=self.status,
            mcp_calls=("get_payment",),
            shop_id=SHOP,
        )


class QuietServer(uvicorn.Server):
    def install_signal_handlers(self):
        return None


class Running:
    def __init__(self, app, port):
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", access_log=False)
        self.server = QuietServer(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self):
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started:
            if time.time() > deadline:
                raise RuntimeError("server did not start")
            time.sleep(0.02)

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=5)


def _port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class ContractTest(unittest.TestCase):
    def test_requests_match_the_documented_shapes(self):
        seen = []

        def transport(method, url, headers, body):
            seen.append((method, url, dict(headers), body))
            if url.endswith("/api/v1/auth"):
                payload = {
                    "id": 1,
                    "user_token": "user-from-auth",
                    "name": "Демо",
                    "phone": "79000000000",
                    "login": "demo@ranshe.invalid",
                    "email": "demo@ranshe.invalid",
                    "avatar": "",
                    "is_approved": True,
                    "is_email_confirmed": True,
                }
                return HttpResult(201, {}, json.dumps(payload).encode())
            if method == "DELETE":
                return HttpResult(204, {}, b"")
            return HttpResult(200, {}, json.dumps({"success": True, "data": [], "meta": []}).encode())

        client = YClientsClient(
            base_url="http://yclients.test",
            partner_token="partner-test",
            user_token="user-test",
            transport=transport,
        )
        auth = YClientsClient(
            base_url="http://yclients.test",
            partner_token="partner-test",
            transport=transport,
        )
        auth.authenticate("demo@ranshe.invalid", "secret")
        client.get_company(CLINIC)
        client.list_services(CLINIC)
        client.get_service(CLINIC, 25184394)
        client.list_staff(CLINIC)
        client.get_staff(CLINIC, 3094597)
        client.search_clients(CLINIC)
        client.get_client(CLINIC, 15)
        client.list_records(CLINIC, page=1, count=50, with_deleted=1)
        client.get_record(CLINIC, RECORD_IDS["apt-clinic-freed"])
        client.create_record(
            CLINIC,
            {
                "staff_id": 3094597,
                "services": [{"id": 25184394, "first_cost": 6800, "discount": 0, "cost": 6800}],
                "client": {"phone": "79000000001", "name": "Марина", "email": ""},
                "datetime": "2026-12-05 14:00:00",
                "seance_length": 1800,
                "save_if_busy": False,
                "send_sms": False,
            },
        )
        client.update_record(
            CLINIC,
            10,
            {
                "staff_id": 3094597,
                "datetime": "2026-12-05 15:00:00",
                "seance_length": 1800,
                "attendance": 2,
                "api_id": "apt-clinic-ilya",
            },
        )
        client.delete_record(CLINIC, 10)
        client.book_dates(CLINIC, staff_id=3094597, service_ids=[25184394], date="2026-12-05")
        client.book_times(CLINIC, 3094597, "2026-12-05", service_ids=[25184394])
        client.get_webhook_settings(CLINIC)
        client.set_webhook_settings(
            CLINIC,
            {"urls": ["https://example.invalid/yclients/webhook"], "active": 1, "record": 1},
        )

        paths = [(method, url.split("yclients.test", 1)[1], headers, body) for method, url, headers, body in seen]
        self.assertEqual(auth.user_token, "user-from-auth")
        self.assertEqual(paths[0][0], "POST")
        self.assertEqual(paths[0][1], "/api/v1/auth")
        self.assertEqual(json.loads(paths[0][3]), {"login": "demo@ranshe.invalid", "password": "secret"})
        self.assertEqual(paths[0][2]["Authorization"], "Bearer partner-test")
        self.assertNotIn("User ", paths[0][2]["Authorization"])
        expected = [
            "/api/v1/company/997441/",
            "/api/v1/company/997441/services",
            "/api/v1/company/997441/services/25184394",
            "/api/v1/company/997441/staff",
            "/api/v1/company/997441/staff/3094597",
            "/api/v1/company/997441/clients/search",
            "/api/v1/client/997441/15",
            "/api/v1/records/997441?page=1&count=50&with_deleted=1",
            "/api/v1/record/997441/1561921428",
            "/api/v1/records/997441",
            "/api/v1/record/997441/10",
            "/api/v1/record/997441/10",
            "/api/v1/book_dates/997441?staff_id=3094597&date=2026-12-05&service_ids%5B%5D=25184394",
            "/api/v1/book_times/997441/3094597/2026-12-05?service_ids%5B%5D=25184394",
            "/api/v1/hooks_settings/997441",
            "/api/v1/hooks_settings/997441",
        ]
        self.assertEqual([item[1] for item in paths[1:]], expected)
        for method, url, headers, body in paths:
            self.assertEqual(headers["Accept"], ACCEPT)
            self.assertEqual(headers["Content-Type"], "application/json")
            if "/book_" in url or url.endswith("/api/v1/auth"):
                self.assertNotIn("User ", headers["Authorization"])
            else:
                self.assertEqual(headers["Authorization"], "Bearer partner-test, User user-test")
        search = json.loads(paths[6][3])
        self.assertEqual(search["page"], 1)
        self.assertIn("filters", search)
        self.assertIn("fields", search)
        created = json.loads(paths[10][3])
        for key in ("staff_id", "services", "client", "datetime", "seance_length", "save_if_busy", "send_sms"):
            self.assertIn(key, created)
        hooks = json.loads(paths[16][3])
        self.assertEqual(hooks["urls"], ["https://example.invalid/yclients/webhook"])
        self.assertEqual(hooks["active"], 1)
        self.assertIsNone(paths[12][3])

    def test_errors_do_not_echo_the_token(self):
        def transport(method, url, headers, body):
            return HttpResult(
                401,
                {},
                json.dumps({"success": False, "data": None, "meta": {"message": "Не авторизован"}}).encode(),
            )

        client = YClientsClient(
            base_url="http://yclients.test",
            partner_token="super-secret-token",
            user_token="user-secret",
            transport=transport,
        )
        with self.assertRaises(PrecheckError) as caught:
            client.get_company(1)
        self.assertNotIn("super-secret-token", str(caught.exception))
        self.assertNotIn("user-secret", str(caught.exception))
        self.assertIn("Не авторизован", str(caught.exception))


class EmulatorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sent = []

        def deliver(url, payload):
            self.sent.append((url, payload))
            return 200

        self.app = create_emulator(
            str(Path(self.tmp.name) / "emu.sqlite"),
            now=NOW,
            partner_token=DEMO_PARTNER,
            user_token=DEMO_USER,
            login=DEMO_LOGIN,
            password=DEMO_PASSWORD,
            webhook_url="http://app.test/yclients/webhook",
            deliver=deliver,
        )
        self.addCleanup(self.app.state.conn.close)

    def test_validation_shapes_journal_and_webhook(self):
        with TestClient(self.app) as client:
            missing = client.get(f"/api/v1/records/{CLINIC}")
            self.assertEqual(missing.status_code, 401, missing.text)
            self.assertEqual(missing.json()["meta"]["message"], "Не указаны авторизационные данные")
            wrong_accept = client.get(f"/api/v1/company/{CLINIC}/", headers=_headers(accept=False) | {"Accept": "application/json"})
            self.assertEqual(wrong_accept.status_code, 400, wrong_accept.text)
            public = client.get(f"/api/v1/book_times/{CLINIC}/3094597/2026-12-05")
            self.assertEqual(public.status_code, 401, public.text)
            self.assertEqual(public.json()["message"], "Authorization token required")
            authed = client.post(
                "/api/v1/auth",
                headers=_headers(user=False),
                json={"login": DEMO_LOGIN, "password": DEMO_PASSWORD},
            )
            self.assertEqual(authed.status_code, 201, authed.text)
            self.assertEqual(authed.json()["user_token"], DEMO_USER)
            self.assertNotIn("success", authed.json())
            bad_password = client.post(
                "/api/v1/auth",
                headers=_headers(user=False),
                json={"login": DEMO_LOGIN, "password": "nope"},
            )
            self.assertEqual(bad_password.status_code, 401, bad_password.text)
            company = client.get(f"/api/v1/company/{CLINIC}/", headers=_headers())
            self.assertEqual(company.status_code, 200, company.text)
            self.assertEqual(company.json()["data"]["id"], CLINIC)
            self.assertIn("title", company.json()["data"])
            self.assertEqual(company.json()["meta"], {})
            services = client.get(f"/api/v1/company/{CLINIC}/services", headers=_headers())
            self.assertTrue(any(item["title"] == "Первичный приём терапевта" for item in services.json()["data"]))
            self.assertIn("price_min", services.json()["data"][0])
            staff = client.get(f"/api/v1/company/{CLINIC}/staff", headers=_headers())
            self.assertEqual(staff.json()["data"][0]["name"], "Ольга Белова")
            found = client.post(
                f"/api/v1/company/{CLINIC}/clients/search",
                headers=_headers(),
                json={"page": 1, "page_size": 50, "filters": [{"type": "quick_search", "state": {"value": "Павел"}}]},
            )
            self.assertEqual(found.status_code, 200, found.text)
            self.assertEqual(found.json()["data"][0]["name"], "Павел Ершов")
            one = client.get(f"/api/v1/client/{CLINIC}/15", headers=_headers())
            self.assertEqual(one.json()["data"]["id"], 15)
            records = client.get(f"/api/v1/records/{CLINIC}?count=50", headers=_headers())
            self.assertTrue(any(item["api_id"] == "apt-clinic-freed" for item in records.json()["data"]))
            self.assertIn("page", records.json()["meta"])
            busy = client.get(
                f"/api/v1/book_times/{CLINIC}/3094597/2026-12-05?service_ids[]=25184394",
                headers=_headers(user=False),
            )
            self.assertEqual(busy.status_code, 200, busy.text)
            self.assertTrue(all(isinstance(item["datetime"], int) for item in busy.json()["data"]))
            self.assertNotIn("14:00", [item["time"] for item in busy.json()["data"]])
            dates = client.get(
                f"/api/v1/book_dates/{CLINIC}?staff_id=3094597&date=2026-12-05",
                headers=_headers(user=False),
            )
            self.assertIn("12", dates.json()["data"]["booking_days"])
            self.assertTrue(all(isinstance(item, int) for item in dates.json()["data"]["booking_dates"]))
            created = client.post(
                f"/api/v1/records/{CLINIC}",
                headers=_headers(),
                json={
                    "staff_id": 3094597,
                    "services": [{"id": 25184394, "cost": 6800}],
                    "client": {"phone": "79001112233", "name": "Проверка", "email": "check@example.invalid"},
                    "datetime": "2026-12-06 11:00:00",
                    "seance_length": 1800,
                    "save_if_busy": False,
                    "send_sms": False,
                    "api_id": "extra",
                },
            )
            self.assertEqual(created.status_code, 201, created.text)
            self.assertIsInstance(created.json()["data"], list)
            record_id = created.json()["data"][0]["id"]
            read = client.get(f"/api/v1/record/{CLINIC}/{record_id}", headers=_headers())
            self.assertEqual(read.json()["data"]["api_id"], "extra")
            updated = client.put(
                f"/api/v1/record/{CLINIC}/{record_id}",
                headers=_headers(),
                json={"comment": "перенос", "attendance": 2},
            )
            self.assertEqual(updated.status_code, 201, updated.text)
            self.assertEqual(updated.json()["data"]["comment"], "перенос")
            broken = client.post(f"/api/v1/records/{CLINIC}", headers=_headers(), json={"comment": "нет полей"})
            self.assertEqual(broken.status_code, 422, broken.text)
            removed = client.delete(f"/api/v1/record/{CLINIC}/{record_id}", headers=_headers())
            self.assertEqual(removed.status_code, 204, removed.text)
            self.assertEqual(removed.content, b"")
            gone = client.get(f"/api/v1/record/{CLINIC}/{record_id}", headers=_headers())
            self.assertTrue(gone.json()["data"]["deleted"])
            self.assertEqual(self.sent[-1][1]["status"], "delete")
            self.assertEqual(self.sent[-1][1]["resource"], "record")
            hooks = client.get(f"/api/v1/hooks_settings/{CLINIC}", headers=_headers())
            self.assertEqual(hooks.json()["data"]["record"], 1)
            self.assertIsInstance(hooks.json()["data"]["urls"], list)
            saved = client.post(
                f"/api/v1/hooks_settings/{CLINIC}",
                headers=_headers(),
                json={"urls": ["https://example.invalid/yclients/webhook"], "active": 1, "record": 1},
            )
            self.assertEqual(saved.status_code, 200, saved.text)
            self.assertEqual(saved.json()["data"]["active"], 1)
            page = client.get(f"/?company_id={CLINIC}&date=2026-12-05")
            self.assertEqual(page.status_code, 200, page.text)
            self.assertIn("Отменить запись", page.text)
            self.assertIn("Павел Ершов", page.text)
            self.assertIn("Ольга Белова", page.text)
            cancelled = client.post(f"/journal/cancel/{CLINIC}/{RECORD_IDS['apt-clinic-freed']}?date=2026-12-05")
            self.assertEqual(cancelled.status_code, 200, cancelled.text)
            self.assertIn("отменена", cancelled.text)
            event = self.sent[-1][1]
            parsed = parse_record_webhook(event)
            self.assertEqual(parsed.status, "delete")
            self.assertEqual(parsed.resource_id, RECORD_IDS["apt-clinic-freed"])
            self.assertTrue(event["data"]["deleted"])
            self.assertEqual(event["data"]["attendance"], -1)
            self.assertEqual(event["data"]["api_id"], "apt-clinic-freed")
            free = client.get(
                f"/api/v1/book_times/{CLINIC}/3094597/2026-12-05?service_ids[]=25184394",
                headers=_headers(user=False),
            )
            self.assertIn("14:00", [item["time"] for item in free.json()["data"]])
            feed = client.get(f"/journal/feed?company_id={CLINIC}&date=2026-12-05").json()
            blob = json.dumps(feed["log"], ensure_ascii=False)
            self.assertNotIn(DEMO_PARTNER, blob)
            self.assertNotIn(DEMO_USER, blob)
            self.assertNotIn(DEMO_PASSWORD, blob)
            self.assertTrue(any(item["direction"] == "out" and item["body"]["resource"] == "record" for item in feed["log"]))
            self.assertTrue(any(item["direction"] == "in" and item["path"].startswith("/api/v1/records/") for item in feed["log"]))

    def test_journal_links_follow_the_public_prefix(self):
        headers = {"X-Forwarded-Prefix": "/yclients"}
        with TestClient(self.app) as client:
            page = client.get(f"/?company_id={CLINIC}&date=2026-12-05", headers=headers)
            self.assertEqual(page.status_code, 200, page.text)
            self.assertIn(f'href="/yclients/?company_id={CLINIC}&date=2026-12-05"', page.text)
            self.assertIn('action="/yclients/"', page.text)
            self.assertIn(f'action="/yclients/journal/cancel/{CLINIC}/', page.text)
            self.assertIn('"/yclients" + \'/journal/feed\'', page.text)
            self.assertNotIn("action=\"/journal/cancel/", page.text)
            feed = client.get(f"/journal/feed?company_id={CLINIC}&date=2026-12-05", headers=headers)
            self.assertIn(f'"/yclients/journal/cancel/{CLINIC}/', feed.text)
            cancelled = client.post(
                f"/journal/cancel/{CLINIC}/{RECORD_IDS['apt-clinic-freed']}?date=2026-12-05",
                headers=headers,
                follow_redirects=False,
            )
            self.assertEqual(cancelled.status_code, 303, cancelled.text)
            self.assertEqual(
                cancelled.headers["location"],
                f"/yclients/?company_id={CLINIC}&date=2026-12-05",
            )
        mounted = create_emulator(
            str(Path(self.tmp.name) / "prefixed.sqlite"),
            now=NOW,
            env={"YCLIENTS_EMULATOR_ROOT_PATH": "/yclients/"},
            deliver=lambda url, payload: 200,
        )
        self.addCleanup(mounted.state.conn.close)
        with TestClient(mounted) as client:
            page = client.get("/")
            self.assertIn('action="/yclients/"', page.text)
            self.assertIn('"/yclients" + \'/journal/feed\'', page.text)


class FlowTest(unittest.TestCase):
    def test_journal_cancel_webhook_and_api_rebook(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app_port = _port()
        emu_port = _port()
        env = {
            "YCLIENTS_BASE_URL": f"http://127.0.0.1:{emu_port}",
            "YCLIENTS_PARTNER_TOKEN": DEMO_PARTNER,
            "YCLIENTS_USER_TOKEN": DEMO_USER,
            "YCLIENTS_COMPANIES": f"clinic-svetlaya={CLINIC},barbershop-ugol={BARBER}",
            "YOOKASSA_SHOP_ID": SHOP,
            "LLM_PROVIDER": "demo",
        }
        app = create_app(str(Path(tmp.name) / "app.sqlite"), FIXTURE, now=NOW, env=env)
        emulator = create_emulator(
            str(Path(tmp.name) / "emu.sqlite"),
            now=NOW,
            partner_token=DEMO_PARTNER,
            user_token=DEMO_USER,
            login=DEMO_LOGIN,
            password=DEMO_PASSWORD,
            webhook_url=f"http://127.0.0.1:{app_port}/yclients/webhook",
        )
        gateway = Scripted()
        app.state.gateway = gateway
        servers = [Running(emulator, emu_port), Running(app, app_port)]
        for server in servers:
            server.start()
        self.addCleanup(app.state.store.conn.close)
        self.addCleanup(emulator.state.conn.close)
        for server in servers:
            self.addCleanup(server.stop)
        try:
            with httpx.Client(timeout=10) as http:
                cancelled = http.post(
                    f"http://127.0.0.1:{emu_port}/journal/cancel/{CLINIC}/{RECORD_IDS['apt-clinic-freed']}?date=2026-12-05",
                    follow_redirects=True,
                )
                self.assertEqual(cancelled.status_code, 200, cancelled.text)
                case_id = _wait_case(http, app_port)
                case = http.get(f"http://127.0.0.1:{app_port}/cases/{case_id}").json()
                self.assertEqual(case["kind"], "clinic")
                self.assertEqual(case["amount"], "340.00 RUB")
                self.assertEqual(
                    sorted(item["client_name"] for item in case["pool"]),
                    ["Илья Петров", "Марина Ковалёва", "Светлана Орлова"],
                )
                self.assertEqual(app.state.reader.name, "deterministic")
                dialogue = next(item for item in case["dialogues"] if item["client_id"] == "cl-ilya")
                agreed = http.post(
                    f"http://127.0.0.1:{app_port}/chat/{dialogue['id']}/messages",
                    json={"text": "Беру это время"},
                )
                self.assertEqual(agreed.status_code, 200, agreed.text)
                self.assertIn(LINK, agreed.json()["confirmation_url"])
                waiting = http.post(f"http://127.0.0.1:{app_port}/payments/{agreed.json()['payment_id']}/confirm")
                self.assertEqual(waiting.json()["paid"], "pending")
                gateway.status = "succeeded"
                moved = http.post(f"http://127.0.0.1:{app_port}/payments/{agreed.json()['payment_id']}/confirm")
                self.assertEqual(moved.status_code, 200, moved.text)
                self.assertEqual(moved.json()["paid"], "succeeded")
                self.assertEqual(moved.json()["winner"], "Илья Петров")
                rows = {
                    item["id"]: item
                    for item in http.get(f"http://127.0.0.1:{app_port}/yclients/appointments").json()["appointments"]
                }
                self.assertEqual(rows["apt-clinic-freed"]["status"], "rebooked")
                self.assertEqual(rows["apt-clinic-ilya"]["starts_at"], rows["apt-clinic-freed"]["starts_at"])
                remote = http.get(
                    f"http://127.0.0.1:{emu_port}/api/v1/records/{CLINIC}?count=50&with_deleted=1",
                    headers=_headers(),
                )
                self.assertEqual(remote.status_code, 200, remote.text)
                by_api = {item["api_id"]: item for item in remote.json()["data"]}
                self.assertTrue(by_api["apt-clinic-freed"]["deleted"])
                self.assertEqual(by_api["apt-clinic-ilya"]["staff_id"], 3094597)
                self.assertIn("14:00:00", by_api["apt-clinic-ilya"]["datetime"])
                self.assertEqual(by_api["apt-clinic-ilya"]["attendance"], 2)
                feed = http.get(f"http://127.0.0.1:{emu_port}/journal/feed?company_id={CLINIC}&date=2026-12-05").json()
                paths = [item["path"] for item in feed["log"]]
                self.assertTrue(any("/api/v1/book_times/" in path for path in paths))
                self.assertTrue(any("/api/v1/company/" in path and path.endswith("/clients/search") for path in paths))
                self.assertTrue(any(path.startswith("/api/v1/hooks_settings/") for path in paths))
                self.assertTrue(any(item["method"] == "PUT" and "/api/v1/record/" in item["path"] for item in feed["log"]))
                self.assertTrue(any(item["direction"] == "out" and item["body"]["status"] == "delete" for item in feed["log"]))
                blob = json.dumps(feed["log"], ensure_ascii=False)
                self.assertNotIn(DEMO_PARTNER, blob)
                barber = http.post(f"http://127.0.0.1:{app_port}/yclients/appointments/apt-barber-freed/cancel")
                self.assertEqual(barber.status_code, 200, barber.text)
                self.assertEqual(barber.json()["kind"], "barbershop")
                self.assertEqual(barber.json()["amount"], "120.00 RUB")
                time.sleep(0.4)
                admin = http.get(f"http://127.0.0.1:{app_port}/admin").text
                self.assertEqual(len(set(re.findall(r"/admin/cases/(case-[0-9a-f]+)", admin))), 2)
                remote_barber = http.get(
                    f"http://127.0.0.1:{emu_port}/api/v1/record/{BARBER}/{RECORD_IDS['apt-barber-freed']}",
                    headers=_headers(),
                )
                self.assertTrue(remote_barber.json()["data"]["deleted"])
        finally:
            for server in servers:
                server.stop()


def _wait_case(http, port):
    deadline = time.time() + 8
    page = None
    while time.time() < deadline:
        page = http.get(f"http://127.0.0.1:{port}/admin")
        found = re.search(r"/admin/cases/(case-[0-9a-f]+)", page.text)
        if found:
            return found.group(1)
        time.sleep(0.05)
    raise AssertionError(page.text if page is not None else "admin page did not load")


if __name__ == "__main__":
    unittest.main()
