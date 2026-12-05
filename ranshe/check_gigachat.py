"""Check a conversational answer and an explicit decision with synthetic appointment data."""

import getpass
import sys

from ranshe.config import server_env
from ranshe.errors import PrecheckError
from ranshe.interpret import build_reader


def main():
    env = dict(server_env(), LLM_PROVIDER="gigachat")
    if not any(env.get(k) for k in ("GIGACHAT_CREDENTIALS", "GIGACHAT_CLIENT_ID", "GIGACHAT_CLIENT_SECRET")) and sys.stdin.isatty():
        env["GIGACHAT_CREDENTIALS"] = getpass.getpass(
            "Authorization Key GigaChat (ввод скрыт): "
        )
    try:
        reader = build_reader(env)
        facts = {"service": "Стрижка", "duration_minutes": 45, "offer_status": "open"}
        answer = reader.respond("Сколько длится стрижка?", facts)
        model = reader.completer.model_name
        if answer.action or not any(s in answer.reply.casefold() for s in ("45", "сорок пять")):
            print(f"{model}: не получен ответ о длительности стрижки.", file=sys.stderr)
            return 1
        decision = reader.respond(
            "Сегодня у меня другие планы, пожалуйста, сохраните прежнюю дату.", facts
        )
        if decision.action != "decline":
            print(
                f"{model}: ожидали явный отказ от переноса, получили {decision.action}.",
                file=sys.stderr,
            )
            return 1
        print(
            f"{model}: получен текстовый ответ про 45 минут и отдельный отказ от переноса (decline)."
        )
        return 0
    except PrecheckError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
