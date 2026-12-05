"""Precheck story: pool, dialogue, first payment, both businesses, dry-run."""

import os
import sys
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ranshe.clock import MOSCOW  # noqa: E402
from ranshe.errors import PrecheckError  # noqa: E402
from ranshe.interpret import keyword_interpret  # noqa: E402
from ranshe.money import deposit_amount  # noqa: E402
from ranshe.run import main, run_fixture  # noqa: E402
from ranshe.schedule import default_fixture_path  # noqa: E402

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=MOSCOW)
FIXTURE = default_fixture_path()


def story(env=None):
    return run_fixture(FIXTURE, env or {}, now=NOW)


class StoryTest(unittest.TestCase):
    def test_both_businesses_share_the_story(self):
        reports = story()
        self.assertEqual([item.business.kind for item in reports], ["clinic", "barbershop"])
        for report in reports:
            self.assertEqual(report.business.deposit_rate, Decimal("0.05"))
            self.assertEqual(
                report.amount_label,
                f"{deposit_amount(report.business.service.price, report.business.deposit_rate)} RUB",
            )
            self.assertNotEqual(report.amount_label, "500.00 RUB")
            self.assertGreaterEqual(len(report.pool), 3)
            opens = [event for event in report.events if event.kind == "open"]
            replies = [event for event in report.events if event.kind == "client"]
            self.assertGreaterEqual(len(opens), 3)
            self.assertTrue(all(report.events.index(event) < report.events.index(replies[0]) for event in opens))
            self.assertEqual(len([event for event in report.events if event.kind == "invoice"]), 1)
            self.assertEqual(len([event for event in report.events if event.kind == "payment"]), 1)
            self.assertEqual(report.invoice_mode, "dry-run")
            self.assertEqual(report.payment_mode, "dry-run")
            self.assertIn("FAKE-NOT-A-CHARGE", report.link)
            self.assertNotIn("yookassa.ru", report.link)
            self.assertIn(report.declined[0], report.told_slot_gone)
            self.assertNotIn(report.winner, report.told_slot_gone)
            channels = {event.channel for event in opens}
            self.assertIn("telegram", channels)
            self.assertTrue(channels & {"sms", "email"})

    def test_clinic_decline_then_pay(self):
        clinic = story()[0]
        self.assertEqual(clinic.declined, ("Марина Ковалёва",))
        self.assertEqual(clinic.winner, "Илья Петров")
        self.assertEqual(clinic.amount_label, "340.00 RUB")
        self.assertEqual(
            [event.client_name for event in clinic.events if event.kind == "open"],
            ["Марина Ковалёва", "Илья Петров", "Светлана Орлова"],
        )
        self.assertEqual(clinic.told_slot_gone, ("Марина Ковалёва", "Светлана Орлова"))
        gone = [event.text for event in clinic.events if event.kind == "slot_gone"]
        self.assertTrue(all("FAKE-NOT-A-CHARGE" not in text for text in gone))
        invoice = next(event for event in clinic.events if event.kind == "invoice")
        self.assertEqual(invoice.client_name, "Илья Петров")
        self.assertIn(clinic.link, invoice.text)
        excluded = {item.name for item in clinic.excluded}
        self.assertIn("Олег Ближний", excluded)
        self.assertIn("Нина Другая", excluded)
        self.assertNotIn("Павел Ершов", [item.person.name for item in clinic.pool])

    def test_barbershop_same_flow_different_price(self):
        barber = story()[1]
        self.assertEqual(barber.declined, ("Артём Сафин",))
        self.assertEqual(barber.winner, "Лена Григорьева")
        self.assertEqual(barber.amount_label, "120.00 RUB")
        self.assertIn("Глеб Никитин", barber.told_slot_gone)
        self.assertIn("Павел Завтрашний", {item.name for item in barber.excluded})
        self.assertIn("Роман Бороды", {item.name for item in barber.excluded})

    def test_slot_is_two_hours_out_and_pool_is_much_later(self):
        clinic = story()[0]
        self.assertEqual(clinic.business.freed.starts_at - NOW, timedelta(hours=2))
        for candidate in clinic.pool:
            self.assertGreaterEqual(candidate.visit.starts_at - clinic.business.freed.starts_at, timedelta(days=7))

    def test_sms_and_email_carry_the_same_web_chat(self):
        clinic = story()[0]
        sms = next(event for event in clinic.events if event.kind == "open" and event.channel == "sms")
        email = next(event for event in clinic.events if event.kind == "open" and event.channel == "email")
        self.assertIn("https://dry-run.invalid/ranshe/chat/", sms.text)
        self.assertIn("https://dry-run.invalid/ranshe/chat/", email.text)
        self.assertIn("веб-чате", sms.text)
        self.assertNotEqual(sms.text, email.text)

    def test_deposit_follows_the_business_rate(self):
        self.assertEqual(deposit_amount(Decimal("6800.00"), Decimal("0.05")), Decimal("340.00"))
        self.assertEqual(deposit_amount(Decimal("2400.00"), Decimal("0.05")), Decimal("120.00"))
        self.assertEqual(deposit_amount(Decimal("2000.00"), Decimal("0.10")), Decimal("200.00"))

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
            code = main(argv=[], env={}, stdout=stdout, stderr=stderr)
        self.assertEqual(code, 0, stderr.getvalue())
        text = stdout.getvalue()
        self.assertIn("Марина Ковалёва", text)
        self.assertIn("Лена Григорьева", text)
        self.assertIn("340.00 RUB", text)
        self.assertIn("120.00 RUB", text)
        self.assertIn("FAKE-NOT-A-CHARGE", text)
        self.assertNotIn("500.00", text)
        self.assertNotIn("хочу раньше", text.casefold())

    def test_command_process(self):
        env = os.environ.copy()
        for key in (
            "YOOKASSA_MCP_TOKEN",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
            "OPENAI_API_KEY",
            "LLM_API_KEY",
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


if __name__ == "__main__":
    unittest.main()
