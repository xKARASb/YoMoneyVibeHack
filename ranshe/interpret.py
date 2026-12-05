"""How a client reply is read. Clear phrases stay in code. A model is used only when a key is set and the phrase is not clear."""

import base64
import json
import re
from dataclasses import dataclass

from ranshe.errors import PrecheckError
from ranshe.gigachat import GigaChatCompleter
from ranshe.llm import OpenAICompatibleCompleter

_DECLINE = ("не смогу", "не успею", "оставлю свою", "не буду", "в следующий раз")


def keyword_interpret(text: str) -> str:
    folded = text.casefold().replace("ё", "е")
    if "?" in folded:
        return "unclear"
    if re.search(r"\bне\s+(?:согласен|согласна|беру)\b", folded):
        return "decline"
    if any(mark in folded for mark in _DECLINE):
        return "decline"
    if re.search(r"\b(?:беру|согласен|согласна)\b", folded):
        return "agree"
    return "unclear"


@dataclass(frozen=True)
class Decision:
    action: str
    source: str
    reply: str = ""


class ReplyReader:
    def __init__(self, completer: OpenAICompatibleCompleter | GigaChatCompleter | None = None):
        self.completer = completer
        self.name = "language-model" if completer is not None else "deterministic"

    def interpret(self, text: str) -> str:
        action, _ = self.interpret_with_source(text)
        return action

    def interpret_with_source(self, text: str) -> tuple[str, str]:
        decision = self.respond(text)
        return decision.action, decision.source

    def respond(self, text: str, context=None) -> Decision:
        quick = keyword_interpret(text)
        if quick != "unclear" or self.completer is None:
            return Decision(quick, "local")
        raw = self.completer.complete(
            "Ты администратор сервиса записи «Раньше». Верни JSON с полями action и reply. "
            "Определи action по последней реплике: agree — явно принимает предложенное время, "
            "decline — явно отказывается, unclear — вопрос, условное согласие, приветствие или другая тема. "
            "В reply ответь клиенту по-русски в одном-трёх предложениях. Отвечай прямо на его вопрос "
            "по фактам записи. Учитывай переписку и не повторяй приглашение в каждой реплике. "
            "При нехватке сведений задай один конкретный вопрос. На постороннюю просьбу кратко "
            "объясни, с чем можешь помочь. Сведения о доступности бери из текущего статуса, "
            "а не из старых приглашений. Не предлагай закрытое окно, не придумывай цены, даты, "
            "ссылки или совершённые платежи и переносы. Ты отвечаешь на вопросы, действия выполняет сервер.",
            json.dumps({"context": context or {}, "message": text}, ensure_ascii=False),
        )
        raw = raw.strip()
        fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw, flags=re.IGNORECASE | re.DOTALL)
        try:
            data = json.loads(fenced.group(1) if fenced else raw)
            action = data["action"]
            answer = data.get("reply")
        except (json.JSONDecodeError, KeyError, TypeError):
            return Decision("unclear", self.completer.model_name)
        if action not in ("decline", "agree", "unclear"):
            return Decision("unclear", self.completer.model_name)
        if not isinstance(answer, str) or len(answer) > 1800 or re.search(r"https?://|www\.", answer, re.I):
            answer = ""
        return Decision(action, self.completer.model_name, answer.strip())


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
