"""One real model request with a synthetic reply. Never sends messages or creates payments."""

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
        action = reader.interpret(
            "Сегодня у меня другие планы, пожалуйста, сохраните прежнюю дату."
        )
        model = reader.completer.model_name
        if action != "decline":
            print(
                f"{model}: получен ответ, ожидали decline, получили {action}.",
                file=sys.stderr,
            )
            return 1
        print(
            f"{model}: OAuth и генерация прошли. Распознан отказ от текущего предложения (decline)."
        )
        return 0
    except PrecheckError as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
