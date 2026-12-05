"""How a client reply is read. Clear phrases stay in code. A model is used only when a key is set and the phrase is not clear."""

import json
import re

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
    def __init__(self, completer: OpenAICompatibleCompleter | None = None):
        self.completer = completer
        self.name = "language-model" if completer is not None else "deterministic"

    def interpret(self, text: str) -> str:
        quick = keyword_interpret(text)
        if quick != "unclear" or self.completer is None:
            return quick
        raw = self.completer.complete(
            "Разбери ответ клиента о переносе записи. "
            "Верни только JSON {\"action\": \"decline\" | \"agree\" | \"unclear\"}.",
            text,
        )
        try:
            data = json.loads(raw.strip().strip("`"))
            action = data["action"]
        except (json.JSONDecodeError, KeyError, TypeError):
            return "unclear"
        if action not in {"decline", "agree", "unclear"}:
            return "unclear"
        return action


def build_reader(env) -> ReplyReader:
    key = (env.get("LLM_API_KEY") or env.get("OPENAI_API_KEY") or "").strip()
    if not key:
        return ReplyReader()
    base = (env.get("LLM_BASE_URL") or "https://api.openai.com/v1").strip()
    model = (env.get("LLM_MODEL") or env.get("OPENAI_MODEL") or "gpt-4o-mini").strip()
    return ReplyReader(OpenAICompatibleCompleter(api_key=key, base_url=base, model=model))
