"""OpenAI-compatible chat completion. Used only when a model key is set."""

import json

from ranshe.errors import PrecheckError
from ranshe.http import HttpResult


class OpenAICompatibleCompleter:
    def __init__(self, api_key: str, base_url: str, model: str, transport=None):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self.model_name = model
        self._transport = transport

    def complete(self, system: str, user: str) -> str:
        payload = {
            "model": self.model_name,
            "temperature": 0,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
        }
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        result = self._post(
            f"{self._base_url}/chat/completions",
            {
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
            },
            body,
            45,
        )
        text = result.body.decode("utf-8", "replace")
        if self._api_key:
            text = text.replace(self._api_key, "[redacted]")
        if result.status >= 400:
            raise PrecheckError(
                f"Языковая модель ответила HTTP {result.status}: {text[:300]}. "
                "Счёт не создаётся, сообщение никому не отправляется."
            )
        try:
            parsed = json.loads(result.body.decode("utf-8"))
            content = parsed["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError, json.JSONDecodeError) as error:
            raise PrecheckError(
                "Языковая модель вернула ответ без текста. "
                "Счёт не создаётся, сообщение никому не отправляется."
            ) from error
        if isinstance(content, list):
            parts: list[str] = []
            for item in content:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict):
                    parts.append(str(item.get("text") or ""))
            content = "".join(parts)
        if not isinstance(content, str) or not content.strip():
            raise PrecheckError(
                "Языковая модель вернула пустой текст. "
                "Счёт не создаётся, сообщение никому не отправляется."
            )
        return content.strip()

    def _post(self, url: str, headers: dict[str, str], body: bytes, timeout: float) -> HttpResult:
        if self._transport is not None:
            return self._transport(url, headers, body, timeout)
        from ranshe import http

        return http.urllib_post(url, headers, body, timeout)
