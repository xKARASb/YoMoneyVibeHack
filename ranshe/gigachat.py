"""GigaChat reply classifier. Credentials and bearer tokens stay on the server."""

import json
import ssl
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, HTTPSHandler, build_opener

from ranshe.errors import PrecheckError
from ranshe.http import urllib_post

OAUTH_URL = "https://ngw.devices.sberbank.ru:9443/api/v2/oauth"
CHAT_URL = "https://api.giga.chat/v1/chat/completions"
SCOPES = {"GIGACHAT_API_PERS", "GIGACHAT_API_B2B", "GIGACHAT_API_CORP"}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class GigaChatCompleter:
    def __init__(
        self,
        credentials,
        scope="GIGACHAT_API_PERS",
        model="GigaChat-2",
        ca_bundle=None,
        transport=None,
    ):
        if not credentials or any(c.isspace() for c in credentials):
            raise PrecheckError(
                "Введите Authorization Key GigaChat без префикса Basic."
            )
        if scope not in SCOPES:
            raise PrecheckError("Проверьте GIGACHAT_SCOPE в настройках проекта.")
        self.model_name = model
        self._credentials = credentials
        self._scope = scope
        self._token = ""
        self._expires = 0
        self._lock = threading.Lock()
        if transport is None:
            tls = ssl.create_default_context()
            tls.load_verify_locations(cafile=str(Path(__file__).with_name("russian_trusted_root_ca.pem")))
            if ca_bundle:
                try:
                    tls.load_verify_locations(cafile=ca_bundle)
                except (OSError, ssl.SSLError):
                    raise PrecheckError(
                        "Не удалось загрузить GIGACHAT_CA_BUNDLE."
                    ) from None
            opener = build_opener(_NoRedirect(), HTTPSHandler(context=tls))

            def transport(url, headers, body, timeout):
                return urllib_post(url, headers, body, timeout, opener=opener)

        self._post = transport

    def _access_token(self, rejected=None):
        with self._lock:
            if (
                self._token
                and self._token != rejected
                and time.time() + 60 < self._expires
            ):
                return self._token
            response = self._post(
                OAUTH_URL,
                {
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "RqUID": str(uuid.uuid4()),
                    "Authorization": "Basic " + self._credentials,
                },
                urlencode({"scope": self._scope}).encode(),
                12,
            )
            if response.status != 200:
                hint = (
                    "Проверьте ключ и scope проекта."
                    if response.status in (400, 401, 403)
                    else "Проверьте доступность OAuth-сервера."
                )
                raise PrecheckError(f"GigaChat OAuth: HTTP {response.status}. {hint}")
            try:
                payload = json.loads(response.body)
                token = payload["access_token"]
                expires = int(payload["expires_at"]) / 1000
                if not isinstance(token, str) or not token or expires <= time.time():
                    raise ValueError()
            except (TypeError, KeyError, ValueError):
                raise PrecheckError(
                    "GigaChat OAuth вернул некорректный токен или срок действия."
                ) from None
            self._token, self._expires = token, expires
            return token

    def complete(self, system, user):
        body = json.dumps(
            {
                "model": self.model_name,
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                "max_tokens": 320,
                "response_format": {
                    "type": "json_schema",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "action": {
                                "type": "string",
                                "enum": ["agree", "decline", "unclear"],
                            },
                            "reply": {"type": "string"},
                        },
                        "required": ["action", "reply"],
                        "additionalProperties": False,
                    },
                },
            },
            ensure_ascii=False,
        ).encode()
        content = self._generate(body)
        if content is None:
            return '{"action":"unclear"}'
        if content:
            return content

        # The API can return HTTP 200 and finish_reason=stop with empty text
        # for a structured response. A text-only retry cannot authorize payment.
        text_request = {
            "model": self.model_name,
            "max_tokens": 240,
            "messages": [
                {"role": "system", "content": (
                    "Ты администратор сервиса записи. Коротко ответь по-русски на последнее сообщение "
                    "клиента обычным текстом, используя факты о приёме, статус окна и историю диалога. "
                    "Отвечай на заданный вопрос. Не предлагай закрытое окно, не добавляй ссылок, "
                    "не обещай оплату или перенос. Если сведений мало, задай уточняющий вопрос."
                )},
                {"role": "user", "content": user},
            ],
        }
        answer = self._generate(json.dumps(text_request, ensure_ascii=False).encode())
        if not answer:
            raise PrecheckError("GigaChat вернул пустой ответ.")
        return json.dumps({"action": "unclear", "reply": answer}, ensure_ascii=False)

    def _generate(self, body: bytes) -> str | None:
        rejected = None
        for attempt in range(2):
            token = self._access_token(rejected)
            response = self._post(
                CHAT_URL,
                {
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                body,
                25,
            )
            if response.status == 401 and attempt == 0:
                rejected = token
                continue
            if response.status != 200:
                raise PrecheckError(
                    f"GigaChat chat/completions: HTTP {response.status}."
                )
            try:
                choice = json.loads(response.body)["choices"][0]
                if choice.get("finish_reason", "stop") != "stop":
                    return None
                content = choice["message"]["content"]
                if not isinstance(content, str):
                    raise ValueError()
            except (ValueError, KeyError, IndexError, TypeError):
                raise PrecheckError(
                    "GigaChat вернул ответ без текста решения."
                ) from None
            return content.strip()
