"""OpenAI-compatible chat completion. Used only when a model key is set."""

import json
from dataclasses import dataclass

from ranshe.errors import PrecheckError
from ranshe.guards import CHAT_TIMEOUT
from ranshe.http import HttpResult


@dataclass(frozen=True)
class AssistantMessage:
    text: str
    function: str | None = None
    arguments: dict | None = None


def _message_text(message: dict) -> str:
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(part if isinstance(part, str) else part.get("text", "") for part in content)
    if not isinstance(content, str):
        return ""
    return content.strip()


def read_assistant_message(body: bytes) -> AssistantMessage:
    """Only a completed native function call can request an application action."""
    try:
        choice = json.loads(body)["choices"][0]
        message = choice["message"]
        reason = choice["finish_reason"]
        if reason == "stop":
            content = message["content"]
            if isinstance(content, list):
                content = "".join(part if isinstance(part, str) else part.get("text", "") for part in content)
            if (not message.get("function_call") and not message.get("tool_calls")
                    and isinstance(content, str)):
                return AssistantMessage(content.strip())
            raise ValueError()
        if reason == "function_call":
            call = message["function_call"]
        elif reason == "tool_calls" and len(message["tool_calls"]) == 1:
            call = message["tool_calls"][0]["function"]
        else:
            raise ValueError()
        name, args = call["name"], call["arguments"]
        if isinstance(args, str):
            args = json.loads(args)
        if isinstance(name, str) and isinstance(args, dict):
            return AssistantMessage(_message_text(message), name, args)
    except (ValueError, IndexError, KeyError, TypeError, AttributeError, json.JSONDecodeError):
        pass
    raise PrecheckError("Модель не завершила ответ. Попробуйте ещё раз.")


class OpenAICompatibleCompleter:
    def __init__(self, api_key: str, base_url: str, model: str, transport=None):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self.model_name = model
        self._transport = transport

    def complete(self, messages: list, functions: list) -> AssistantMessage:
        payload = {
            "model": self.model_name,
            "temperature": 0,
            "messages": messages,
        }
        if functions:
            payload["tools"] = [{"type": "function", "function": f} for f in functions]
            payload["tool_choice"] = "auto"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        result = self._post(
            f"{self._base_url}/chat/completions",
            {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            body,
            CHAT_TIMEOUT,
        )
        text = result.body.decode("utf-8", "replace")
        if self._api_key:
            text = text.replace(self._api_key, "[redacted]")
        if result.status >= 400:
            raise PrecheckError(
                f"Языковая модель ответила HTTP {result.status}: {text[:300]}. "
                "Счёт не создаётся, сообщение никому не отправляется."
            )
        return read_assistant_message(result.body)

    def _post(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> HttpResult:
        if self._transport is not None:
            return self._transport(url, headers, body, timeout)
        from ranshe import http

        return http.urllib_post(url, headers, body, timeout)
