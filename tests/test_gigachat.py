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


def turn(text="", call=None, reason="stop"):
    message = {"role": "assistant", "content": text}
    if call is not None:
        message["function_call"] = call
    return reply(200, {"choices": [{"message": message, "finish_reason": reason}]})


def decline():
    return turn(call={"name": "keep_current_visit", "arguments": {}}, reason="function_call")


class GigaTests(unittest.TestCase):
    def test_model_can_ask_to_verify_only_the_callers_payment(self):
        call = {"name": "check_payment", "arguments": {}}
        for available in (True, False):
            with self.subTest(available=available):
                replies = iter([token(), turn(call=call, reason="function_call")])
                reader = ReplyReader(GigaChatCompleter("key", transport=lambda *args: next(replies)))
                result = reader.respond("Деньги дошли?", {"can_check_payment": available})
                self.assertEqual(result.action, "check_payment" if available else None)

    def test_other_clients_pending_payment_takes_precedence_over_model_decline(self):
        app = create_app(":memory:", env={"LLM_PROVIDER": "demo"})
        with closing(app.state.store.conn), TestClient(app) as client:
            case = client.post("/yclients/appointments/apt-barber-freed/cancel", json={}).json()
            first, second = case["dialogues"][:2]
            def say(dialogue, text):
                return client.post(f"/chat/{dialogue['id']}/messages", json={"text": text}).json()

            payment = say(first, "Беру это время")
            self.assertTrue(payment["confirmation_url"])
            app.state.reader = build_reader({"GIGACHAT_CREDENTIALS": "test-key"})
            with patch.object(app.state.reader.completer, "_post", side_effect=[token(), decline()]):
                answer = say(second, "да")
            self.assertEqual(answer["intent"], "payment_in_progress")
            self.assertIn("другой клиент", answer["reply"])
            self.assertIsNone(answer["confirmation_url"])

    def test_conversation_and_correction_before_requesting_a_link(self):
        app = create_app(":memory:", env={"GIGACHAT_CREDENTIALS": "test-key"})
        with closing(app.state.store.conn), TestClient(app) as client:
            case = client.post("/yclients/appointments/apt-barber-freed/cancel", json={}).json()
            chat = "/chat/" + case["dialogues"][1]["id"]
            when = case["slot"][:16].replace("T", " ")
            function = {"name": "request_payment_link", "arguments": {"start_at": when}}
            answers = [token(), decline(), turn("Кирилл Орлов. Аванс за стрижку — 120 ₽."),
                       turn("Поняла, вам подходит только вечер. Другое окно пока не подтверждено."),
                       turn(call={**function, "arguments": {"start_at": "2000-01-01 18:00"}}, reason="function_call"),
                       turn(call=function, reason="function_call"), turn(call=function, reason="function_call")]
            with patch.object(app.state.reader.completer, "_post", side_effect=answers) as network:
                def say(text):
                    result = client.post(chat + "/messages", json={"text": text})
                    self.assertEqual(result.status_code, 200, result.text)
                    return result.json()

                self.assertEqual(say("Пока оставьте прежнюю дату")["intent"], "decline")
                question = say("А кто мастер и какой аванс?")
                self.assertEqual(question["reply"], "Кирилл Орлов. Аванс за стрижку — 120 ₽.")
                self.assertIsNone(question["intent"])
                correction = say("Беру, только если после шести. Я раньше не успеваю.")
                self.assertIsNone(correction["payment_id"])
                self.assertIn("вечер", correction["reply"])
                request = json.loads(network.call_args.args[2])
                self.assertNotIn("response_format", request)
                self.assertIn(question["reply"], [m["content"] for m in request["messages"]])
                self.assertIsNone(say("Вот это вечернее время и оплачу")["payment_id"])
                self.assertIsNone(client.get("/cases/" + case["case_id"]).json()["payment_id"])
                agreement = say("Планы поменялись. Исходное предложенное время подходит, пришлите ссылку.")
                self.assertEqual(agreement["intent"], "agree")
                self.assertTrue(agreement["confirmation_url"])
                self.assertEqual(say("Дайте эту ссылку ещё раз")["payment_id"], agreement["payment_id"])
                report = client.get("/cases/" + case["case_id"]).json()
                intents = [event["reply_intent"] for event in report["events"] if event["kind"] == "client"]
                self.assertEqual(intents, ["decline", None, None, None, "agree", "agree"])
                self.assertEqual(report["declined"], [])
                self.assertEqual(sum(e["kind"] == "payment_link" for e in report["events"]), 1)
                self.assertEqual(network.call_count, 7)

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
                [f["name"] for f in payload["functions"]],
                ["keep_current_visit", "save_client_constraint"],
            )
            return decline()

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
                [{"role": "user", "content": "text"}], []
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
                [{"role": "user", "content": "text"}], []
            )
        self.assertEqual(calls, [OAUTH_URL])

    def test_pair_from_server_environment(self):
        env = {"GIGACHAT_CLIENT_ID": "id", "GIGACHAT_CLIENT_SECRET": "secret"}
        reader = build_reader(env)
        with patch.object(reader.completer, "_post", side_effect=[token(), decline()]) as post:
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
                    side_effect=[token(), decline()],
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
                token(), turn("Я помогаю с записью. Подойдёт предложенное время?"), decline()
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
                             [("GigaChat-2", None), ("GigaChat-2", "decline")])
            self.assertIsNone(case["payment_id"])
            self.assertIn("GigaChat-2", client.get("/admin/cases/" + case["case_id"]).text)
            self.assertEqual(network.call_count, 3)

    def test_questions_get_generated_answers_with_history_even_after_expiry(self):
        app = create_app(":memory:", env={"GIGACHAT_CREDENTIALS": "test-key"})
        first = "Аванс за этот приём — 340 рублей."
        second = "Сам приём длится 30 минут."
        with (
            closing(app.state.store.conn), TestClient(app) as client,
            patch.object(app.state.reader.completer, "_post", side_effect=[
                token(), turn(first), turn(second)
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

    def test_text_or_unfinished_call_cannot_authorize_payment(self):
        call = {"name": "request_payment_link", "arguments": {"start_at": "2026-12-06 12:00"}}
        context = {"offer_status": "open", "offered_start": "2026-12-06 12:00"}
        responses = iter([token(), turn(json.dumps(call)), turn(call=call, reason="length")])
        reader = ReplyReader(GigaChatCompleter("key", transport=lambda *args: next(responses)))
        self.assertIsNone(reader.respond("Как это работает?", context).action)
        with self.assertRaises(PrecheckError):
            reader.respond("Как это работает?", context)

    def test_closed_offer_does_not_advertise_or_execute_actions(self):
        def transport(url, headers, body, timeout):
            if url == OAUTH_URL:
                return token()
            payload = json.loads(body)
            self.assertNotIn("functions", payload)
            self.assertEqual(payload["function_call"], "none")
            return turn(call={"name": "request_payment_link", "arguments": {
                "start_at": "2026-12-06 12:00"}}, reason="function_call")
        reader = ReplyReader(GigaChatCompleter("key", transport=transport))
        result = reader.respond("Можно ссылку?", {"offer_status": "expired", "status_detail": "Срок вышел."})
        self.assertIsNone(result.action)
        self.assertEqual(result.reply, "Срок вышел.")

    def test_empty_stop_retries_the_conversation_without_creating_an_action(self):
        replies = iter([token(), turn(), turn("Стрижка длится 45 минут.")])
        reader = ReplyReader(GigaChatCompleter("test-key", transport=lambda *args: next(replies)))
        result = reader.respond("Сколько длится стрижка?")
        self.assertIsNone(result.action)
        self.assertEqual(result.reply, "Стрижка длится 45 минут.")

    def test_slot_can_expire_while_the_model_is_answering(self):
        from datetime import datetime, timedelta
        from ranshe.clock import MOSCOW

        now = datetime.now(MOSCOW)
        app = create_app(":memory:", env={"GIGACHAT_CREDENTIALS": "test-key"}, clock=lambda: now)
        with closing(app.state.store.conn), TestClient(app) as client:
            case = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={}).json()
            start_at = case["slot"][:16].replace("T", " ")
            def transport(url, headers, body, timeout):
                nonlocal now
                if url == OAUTH_URL:
                    return token()
                now += timedelta(minutes=16)
                return turn(call={"name": "request_payment_link", "arguments": {"start_at": start_at}},
                            reason="function_call")
            with patch.object(app.state.reader.completer, "_post", side_effect=transport):
                chat = "/chat/" + case["dialogues"][0]["id"]
                result = client.post(chat + "/messages", json={"text": "Можно ссылку?"}).json()
                self.assertEqual(result["intent"], "expired")
                self.assertIsNone(result["payment_id"])

    def test_thursday_after_seven_is_stored_and_the_next_case_reads_it(self):
        app = create_app(":memory:", env={"GIGACHAT_CREDENTIALS": "test-key"})
        saved = "Сейчас вижу только это окно. Вам подходит оно?"
        later = "Записанное правило на месте, окно прежнее."
        forgotten = "Правило уже не действует."
        call = {
            "name": "save_client_constraint",
            "arguments": {"kind": "time_window", "not_before": "19:00", "weekdays": [3]},
        }
        replies = iter([token(), turn(saved, call=call, reason="function_call"), turn(later), turn(forgotten)])
        with (
            closing(app.state.store.conn),
            TestClient(app) as client,
            patch.object(app.state.reader.completer, "_post", side_effect=lambda *args: next(replies)) as network,
        ):
            opened = client.post("/yclients/appointments/apt-clinic-freed/cancel", json={}).json()
            chat = "/chat/" + opened["dialogues"][0]["id"]
            said = client.post(
                chat + "/messages",
                json={"text": "В четверг после семи, только после семи."},
            ).json()
            self.assertIsNone(said["intent"])
            self.assertIsNone(said["payment_id"])
            self.assertEqual(said["reply"], saved)
            first = client.get("/cases/" + opened["case_id"]).json()
            self.assertIsNone(first["payment_id"])
            self.assertEqual(sum(event["kind"] == "payment_link" for event in first["events"]), 0)
            self.assertEqual(first["constraints"][0]["client_id"], "cl-marina")
            self.assertEqual(first["constraints"][0]["kind"], "time_window")
            self.assertEqual(first["constraints"][0]["not_before"], "19:00")
            self.assertEqual(first["constraints"][0]["weekdays"], [3])
            self.assertNotIn("четверг", json.dumps(first["constraints"], ensure_ascii=False))
            stored = app.state.store.conn.execute(
                "SELECT note, expires_at FROM chat_constraints"
            ).fetchone()
            self.assertIsNone(stored["note"])
            self.assertTrue(stored["expires_at"])
            prompt = json.loads(network.call_args_list[1].args[2])
            self.assertIn("save_client_constraint", [item["name"] for item in prompt["functions"]])
            self.assertIn("названное окно", prompt["messages"][0]["content"])

            app.state.store.conn.execute(
                """
                INSERT INTO appointments (
                    id, business_id, client_id, service_id, specialist, starts_at, status, role
                )
                SELECT 'apt-clinic-freed-next', business_id, client_id, service_id, specialist,
                       starts_at, 'booked', 'freed'
                FROM appointments WHERE id = 'apt-clinic-freed'
                """
            )
            app.state.store.conn.commit()
            nxt = client.post("/yclients/appointments/apt-clinic-freed-next/cancel", json={}).json()
            self.assertEqual(nxt["constraints"], first["constraints"])
            follow = "/chat/" + nxt["dialogues"][0]["id"]
            heard = client.post(follow + "/messages", json={"text": "А что вы запомнили?"}).json()
            self.assertEqual(heard["reply"], later)
            self.assertIsNone(heard["payment_id"])
            remembered = json.loads(network.call_args_list[2].args[2])["messages"][0]["content"]
            self.assertIn('"not_before": "19:00"', remembered)
            self.assertIn("[3]", remembered)

            app.state.store.conn.execute(
                "UPDATE chat_constraints SET expires_at = '2000-01-01T00:00:00+03:00'"
            )
            app.state.store.conn.commit()
            self.assertEqual(client.get("/cases/" + nxt["case_id"]).json()["constraints"], [])
            again = client.post(follow + "/messages", json={"text": "Правило ещё живо?"}).json()
            self.assertEqual(again["reply"], forgotten)
            self.assertNotIn(
                '"not_before": "19:00"',
                json.loads(network.call_args_list[3].args[2])["messages"][0]["content"],
            )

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
