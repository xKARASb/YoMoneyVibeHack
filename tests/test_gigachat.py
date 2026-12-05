import json
import sqlite3
import tempfile
import time
import unittest
import uuid
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from ranshe.app import create_app
from ranshe.db import init_db
from ranshe.errors import PrecheckError
from ranshe.gigachat import CHAT_URL, OAUTH_URL, GigaChatCompleter
from ranshe.http import HttpResult
from ranshe.interpret import ReplyReader, build_reader


def reply(status, payload):
    return HttpResult(status, {}, json.dumps(payload).encode())


def token(value="session"):
    return reply(
        200, {"access_token": value, "expires_at": int((time.time() + 1800) * 1000)}
    )


def completion(action="decline", text="Хорошо, сохраним прежнюю дату."):
    return reply(
        200,
        {
            "choices": [
                {
                    "message": {"content": json.dumps({"action": action, "reply": text})},
                    "finish_reason": "stop",
                }
            ]
        },
    )


class GigaTests(unittest.TestCase):
    def test_oauth_contract_model_and_reuse(self):
        calls = []

        def transport(url, headers, body, timeout):
            calls.append(url)
            if url == OAUTH_URL:
                self.assertEqual(headers["Authorization"], "Basic test-key")
                self.assertEqual(uuid.UUID(headers["RqUID"]).version, 4)
                self.assertEqual(body, b"scope=GIGACHAT_API_PERS")
                return token()
            self.assertEqual(url, CHAT_URL)
            self.assertEqual(headers["Authorization"], "Bearer session")
            payload = json.loads(body)
            self.assertEqual(payload["model"], "GigaChat-2")
            self.assertEqual(
                payload["response_format"]["schema"]["required"], ["action", "reply"]
            )
            return completion()

        reader = ReplyReader(GigaChatCompleter("test-key", transport=transport))
        self.assertEqual(reader.interpret("Сегодня другие планы"), "decline")
        self.assertEqual(reader.interpret("Сегодня другие планы"), "decline")
        self.assertEqual(calls, [OAUTH_URL, CHAT_URL, CHAT_URL])

    def test_401_refreshes_once_and_errors_do_not_leak_secrets(self):
        responses = iter(
            [
                token("one"),
                reply(401, {}),
                token("two"),
                reply(401, {"token": "two", "key": "test-key"}),
            ]
        )
        calls = []

        def transport(url, h, b, t):
            calls.append(url)
            return next(responses)

        with self.assertRaises(PrecheckError) as caught:
            GigaChatCompleter("test-key", transport=transport).complete(
                "system", "text"
            )
        self.assertIn("401", str(caught.exception))
        self.assertNotIn("test-key", str(caught.exception))
        self.assertNotIn("two", str(caught.exception))
        self.assertEqual(calls, [OAUTH_URL, CHAT_URL, OAUTH_URL, CHAT_URL])

    def test_oauth_failure_stops_before_generation(self):
        calls = []

        def transport(url, h, b, t):
            calls.append(url)
            return reply(503, {"key": "sample-private"})

        with self.assertRaisesRegex(PrecheckError, "OAuth: HTTP 503"):
            GigaChatCompleter("test-key", transport=transport).complete(
                "system", "text"
            )
        self.assertEqual(calls, [OAUTH_URL])

    def test_pair_from_server_environment(self):
        env = {"GIGACHAT_CLIENT_ID": "id", "GIGACHAT_CLIENT_SECRET": "secret"}
        reader = build_reader(env)
        with patch.object(reader.completer, "_post", side_effect=[token(), completion()]) as post:
            self.assertEqual(reader.interpret("Сегодня другие планы"), "decline")
            self.assertEqual(post.call_args_list[0].args[1]["Authorization"], "Basic aWQ6c2VjcmV0")
        with self.assertRaises(PrecheckError):
            build_reader({"GIGACHAT_CLIENT_ID": "id"})

    def test_selector(self):
        reader = build_reader(
            {"GIGACHAT_CREDENTIALS": "test-key", "OPENAI_API_KEY": "other"}
        )
        self.assertEqual(reader.completer.model_name, "GigaChat-2")
        self.assertEqual(
            build_reader({"LLM_PROVIDER": "demo", "GIGACHAT_CREDENTIALS": "any"}).name,
            "deterministic",
        )
        with self.assertRaises(PrecheckError):
            build_reader({"LLM_PROVIDER": "gigachat"})
        with self.assertRaises(PrecheckError):
            build_reader(
                {"GIGACHAT_CREDENTIALS": "test-key", "GIGACHAT_SCOPE": "invalid"}
            )

    def test_http_dialogue_and_report_charge_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(
                str(Path(tmp) / "test.sqlite"), env={"GIGACHAT_CREDENTIALS": "test-key"}
            )
            with (
                closing(app.state.store.conn),
                TestClient(app) as client,
                patch.object(
                    app.state.reader.completer,
                    "_post",
                    side_effect=[token(), completion()],
                ) as network,
            ):
                opened = client.post(
                    "/yclients/appointments/apt-clinic-freed/cancel", json={}
                ).json()
                person = opened["dialogues"][0]
                res = client.post(
                    f"/chat/{person['id']}/messages",
                    json={"text": "Сегодня у меня другие планы"},
                )
                self.assertEqual(res.status_code, 200, res.text)
                self.assertEqual(res.json()["intent"], "decline")
                for _ in range(2):
                    report = client.get("/cases/" + opened["case_id"]).json()
                    self.assertIn(person["client_name"], report["declined"])
                    self.assertIsNone(report["payment_id"])
                self.assertEqual(network.call_count, 2)

    def test_unclear_form_reply_stays_in_chat_and_journal_records_the_reader(self):
        app = create_app(":memory:", env={"GIGACHAT_CREDENTIALS": "test-key"})
        with (
            closing(app.state.store.conn),
            TestClient(app) as client,
            patch.object(app.state.reader.completer, "_post", side_effect=[
                token(), completion("unclear", "Я помогаю с записью. Подойдёт предложенное время?")
            ]) as network,
        ):
            case = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={}).json()
            chat = "/chat/" + case["dialogues"][0]["id"]
            posted = client.post(chat + "/messages", data={"text": "Напиши скрипт для Python"}, follow_redirects=False)
            self.assertEqual(posted.status_code, 303, posted.text)
            self.assertEqual(posted.headers["location"], chat)
            self.assertIn("Подойдёт", client.get(chat).text)
            followup = client.post(chat + "/messages", json={"text": "Не смогу"})
            self.assertEqual(followup.json()["intent"], "decline")
            case = client.get("/cases/" + case["case_id"]).json()
            replies = [event for event in case["events"] if event["kind"] == "client"]
            self.assertEqual([(e["reply_source"], e["reply_intent"]) for e in replies],
                             [("GigaChat-2", "unclear"), ("local", "decline")])
            self.assertIsNone(case["payment_id"])
            self.assertIn("GigaChat-2", client.get("/admin/cases/" + case["case_id"]).text)
            self.assertEqual(network.call_count, 2)

    def test_questions_get_generated_answers_with_history_even_after_expiry(self):
        app = create_app(":memory:", env={"GIGACHAT_CREDENTIALS": "test-key"})
        first = "Аванс за этот приём — 340 рублей."
        second = "Сам приём длится 30 минут."
        with (
            closing(app.state.store.conn), TestClient(app) as client,
            patch.object(app.state.reader.completer, "_post", side_effect=[
                token(), completion("unclear", first), completion("unclear", second)
            ]) as network,
        ):
            case = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={}).json()
            chat = "/chat/" + case["dialogues"][0]["id"]
            answer = client.post(chat + "/messages", json={"text": "Какой аванс?"}).json()
            self.assertEqual(answer["reply"], first)
            app.state.store.conn.execute("UPDATE cases SET offer_expires_at = '2000-01-01T00:00:00+03:00'")
            answer = client.post(chat + "/messages", json={"text": "А сколько длится сам приём?"}).json()
            self.assertEqual(answer["intent"], "expired")
            self.assertEqual(answer["reply"], second)
            self.assertIsNone(answer["payment_id"])
            page = client.get(chat).text
            self.assertIn(first, page)
            self.assertIn(second, page)
            messages = json.loads(network.call_args.args[2])["messages"]
            prompt = " ".join(message["content"] for message in messages)
            self.assertIn("Какой аванс?", prompt)
            self.assertIn("340", prompt)
            self.assertIn("expired", prompt)
            self.assertEqual(network.call_count, 3)

    def test_fenced_model_json_preserves_the_answer(self):
        data = {"action": "unclear", "reply": "Приём длится 30 минут."}
        envelope = {"choices": [{"finish_reason": "stop", "message": {
            "content": "```json\n" + json.dumps(data, ensure_ascii=False) + "\n```"
        }}]}
        responses = iter([token(), reply(200, envelope)])
        reader = ReplyReader(GigaChatCompleter("test-key", transport=lambda *args: next(responses)))
        result = reader.respond("А сколько длится приём?")
        self.assertEqual((result.action, result.reply), ("unclear", "Приём длится 30 минут."))

    def test_empty_structured_completion_can_answer_without_authorizing_a_payment(self):
        def text_response(text):
            return reply(200, {"choices": [{"finish_reason": "stop", "message": {"content": text}}]})

        responses = iter([token(), text_response(""), text_response("Приём длится полчаса.")])
        requests = []
        def transport(url, headers, body, timeout):
            if url == CHAT_URL:
                requests.append(json.loads(body))
            return next(responses)

        result = ReplyReader(GigaChatCompleter("test-key", transport=transport)).respond("Сколько это займёт?")
        self.assertEqual((result.action, result.reply), ("unclear", "Приём длится полчаса."))
        self.assertEqual(len(requests), 2)
        self.assertNotIn("response_format", requests[1])

    def test_empty_structured_completion_can_recover_a_classified_reply(self):
        empty = reply(200, {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]})
        responses = iter([token(), empty, completion("agree", "Вам подходит новое время.")])
        reader = ReplyReader(GigaChatCompleter("test-key", transport=lambda *args: next(responses)))
        self.assertEqual(reader.respond("Перенесите меня на предложенное время").action, "agree")

    def test_old_decline_is_migrated(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.execute(
            "CREATE TABLE events (id INTEGER PRIMARY KEY, case_id TEXT, client_id TEXT, client_name TEXT, kind TEXT, body TEXT)"
        )
        db.executemany(
            "INSERT INTO events VALUES(?, 'case', '1','Ира',?,?)",
            [
                (1, "client", "Сегодня у меня другие планы"),
                (2, "agent", "Хорошо, Ира. Запись на завтра остаётся."),
            ],
        )
        init_db(db)
        init_db(db)
        self.assertEqual(
            db.execute("SELECT reply_intent FROM events WHERE id=1").fetchone()[0],
            "decline",
        )
