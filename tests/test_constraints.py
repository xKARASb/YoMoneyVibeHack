import sqlite3
import unittest
from datetime import datetime, timedelta

from ranshe.clock import MOSCOW
from ranshe.constraints import load_constraints, normalize_constraint, save_constraint
from ranshe.db import init_db
from ranshe.gigachat import GigaChatCompleter
from ranshe.interpret import ReplyReader


def turn(text="", call=None, reason="stop"):
    import json

    from ranshe.http import HttpResult

    message = {"role": "assistant", "content": text}
    if call is not None:
        message["function_call"] = call
    body = json.dumps({"choices": [{"message": message, "finish_reason": reason}]}).encode()
    return HttpResult(200, {}, body)


class ConstraintTests(unittest.TestCase):
    def test_fields_are_checked_and_links_do_not_stay_in_the_note(self):
        self.assertIsNone(normalize_constraint({"kind": "invoice"}))
        self.assertIsNone(normalize_constraint({"kind": "time_window", "not_before": "25:00"}))
        self.assertIsNone(normalize_constraint({"kind": "time_window"}))
        self.assertIsNone(normalize_constraint({"kind": "weekdays", "weekdays": [True, 7]}))
        self.assertIsNone(normalize_constraint({"kind": "no_earlier"}))
        self.assertIsNone(normalize_constraint({"kind": "note", "note": "http://evil.example/pay"}))
        self.assertEqual(
            normalize_constraint(
                {
                    "kind": "time_window",
                    "not_before": "7:00",
                    "not_after": "21:00",
                    "weekdays": [3],
                    "note": "четверг см. http://evil.example/x",
                    "start_at": "2000-01-01 18:00",
                }
            ),
            {
                "kind": "time_window",
                "not_before": "07:00",
                "not_after": "21:00",
                "weekdays": [3],
                "note": "четверг см.",
            },
        )

    def test_a_bare_function_does_not_become_a_saved_window_or_a_payment(self):
        import json
        import time

        from ranshe.gigachat import OAUTH_URL
        from ranshe.http import HttpResult

        context = {
            "offer_status": "open",
            "offered_start": "2026-12-06 14:00",
            "offered_time": "6 декабря 2026, 14:00 (Europe/Moscow)",
            "payment_available": True,
        }
        bare = {"name": "save_client_constraint", "arguments": {"kind": "time_window", "not_before": "19:00"}}
        replies = iter([
            turn(call=bare, reason="function_call"),
            turn("Вижу только это окно.", call=bare, reason="function_call"),
            turn(
                call={"name": "request_payment_link", "arguments": {"start_at": "2026-12-06 18:00"}},
                reason="function_call",
            ),
        ])

        def transport(url, headers, body, timeout):
            if url == OAUTH_URL:
                payload = {"access_token": "session", "expires_at": int((time.time() + 1800) * 1000)}
                return HttpResult(200, {}, json.dumps(payload).encode())
            return next(replies)

        reader = ReplyReader(GigaChatCompleter("key", transport=transport))
        missing = reader.respond("В четверг после семи", context)
        self.assertIsNone(missing.action)
        self.assertIsNone(missing.constraint)
        self.assertIn("14:00", missing.reply)
        kept = reader.respond("В четверг после семи", context)
        self.assertIsNone(kept.action)
        self.assertEqual(kept.constraint["not_before"], "19:00")
        self.assertNotIn("weekdays", kept.constraint)
        other = reader.respond("Давайте в шесть", context)
        self.assertIsNone(other.action)
        self.assertIsNone(other.constraint)

    def test_client_facts_are_read_without_writing_their_table(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        self.addCleanup(db.close)
        init_db(db)
        names = {row[1] for row in db.execute("PRAGMA table_info(clients)")}
        self.assertEqual(names, {"business_id", "id", "name", "has_telegram", "phone", "email"})
        self.assertIsNone(
            db.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'client_constraints'"
            ).fetchone()
        )
        db.execute(
            """
            CREATE TABLE client_constraints (
                business_id TEXT, client_id TEXT, not_before TEXT, expires_at TEXT
            )
            """
        )
        db.execute(
            "INSERT INTO client_constraints VALUES ('clinic-svetlaya', 'cl-marina', '18:00', NULL)"
        )
        now = datetime.now(MOSCOW)
        loaded = load_constraints(db, "clinic-svetlaya", "cl-marina", now)
        self.assertEqual(
            loaded,
            [{"client_id": "cl-marina", "kind": "time_window", "not_before": "18:00"}],
        )
        save_constraint(
            db,
            "clinic-svetlaya",
            "cl-marina",
            {"kind": "time_window", "not_before": "19:00", "weekdays": [3]},
            now,
        )
        self.assertEqual(db.execute("SELECT COUNT(*) FROM client_constraints").fetchone()[0], 1)
        visible = load_constraints(db, "clinic-svetlaya", "cl-marina", now)
        self.assertEqual([item["not_before"] for item in visible], ["19:00", "18:00"])
        db.execute("UPDATE chat_constraints SET expires_at = ?", ("2000-01-01T00:00:00+03:00",))
        left = load_constraints(db, "clinic-svetlaya", "cl-marina", now + timedelta(days=1))
        self.assertEqual([item["not_before"] for item in left], ["18:00"])
