"""How a client reply is read. Clear phrases stay in code. A model is used only when a key is set and the phrase is not clear."""

import base64
import json
import re

from ranshe.errors import PrecheckError
from ranshe.gigachat import GigaChatCompleter
from ranshe.llm import OpenAICompatibleCompleter

_DECLINE = ("не смогу", "не успею", "оставлю свою", "не буду", "в следующий раз")


def keyword_interpret(text: str) -> str:
    folded = text.casefold().replace("ё", "е")
    if any(mark in folded for mark in _DECLINE):
        return "decline"
    if re.search(r"(?<!не\s)беру", folded) or "согласен" in folded or "согласна" in folded:
        return "agree"
    return "unclear"


class ReplyReader:
    def __init__(self, completer: OpenAICompatibleCompleter | GigaChatCompleter | None = None):
        self.completer = completer
        self.name = "language-model" if completer is not None else "deterministic"

    def interpret(self, text: str) -> str:
        action, _ = self.interpret_with_source(text)
        return action

    def interpret_with_source(self, text: str) -> tuple[str, str]:
        quick = keyword_interpret(text)
        if quick != "unclear" or self.completer is None:
            return quick, "local"
        raw = self.completer.complete(
            "Разбери ответ клиента о переносе записи. "
            "Верни только JSON {\"action\": \"decline\" | \"agree\" | \"unclear\"}.",
            text,
        )
        try:
            data = json.loads(raw.strip().strip("`"))
            action = data["action"]
        except (json.JSONDecodeError, KeyError, TypeError):
            action = "unclear"
        if action not in ("decline", "agree", "unclear"):
            action = "unclear"
        return action, self.completer.model_name


def build_reader(env) -> ReplyReader:
    provider = (env.get("LLM_PROVIDER") or "auto").strip().lower()
    if provider not in {"auto", "gigachat", "openai", "demo"}:
        raise PrecheckError("LLM_PROVIDER: auto, gigachat, openai или demo.")
    if provider == "demo":
        return ReplyReader()
    credentials = (env.get("GIGACHAT_CREDENTIALS") or "").strip()
    client_id = (env.get("GIGACHAT_CLIENT_ID") or "").strip()
    secret = (env.get("GIGACHAT_CLIENT_SECRET") or "").strip()
    if provider in {"auto", "gigachat"} and not credentials and (client_id or secret):
        if not (client_id and secret):
            raise PrecheckError("Укажите GIGACHAT_CLIENT_ID и GIGACHAT_CLIENT_SECRET вместе.")
        credentials = base64.b64encode(f"{client_id}:{secret}".encode()).decode("ascii")
    if provider == "gigachat" or (provider == "auto" and credentials):
        return ReplyReader(GigaChatCompleter(
            credentials, env.get("GIGACHAT_SCOPE") or "GIGACHAT_API_PERS",
            env.get("GIGACHAT_MODEL") or "GigaChat-2", env.get("GIGACHAT_CA_BUNDLE"),
        ))
    key = (env.get("LLM_API_KEY") or env.get("OPENAI_API_KEY") or "").strip()
    if not key and provider == "openai":
        raise PrecheckError("Для OpenAI нужен LLM_API_KEY или OPENAI_API_KEY.")
    if not key:
        return ReplyReader()
    base = (env.get("LLM_BASE_URL") or "https://api.openai.com/v1").strip()
    model = (env.get("LLM_MODEL") or env.get("OPENAI_MODEL") or "gpt-4o-mini").strip()
    return ReplyReader(OpenAICompatibleCompleter(api_key=key, base_url=base, model=model))
