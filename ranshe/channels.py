"""Channels. Telegram if the client has it. Otherwise SMS or email with one web-chat link."""

import json

from ranshe.errors import PrecheckError
from ranshe.models import Person


def channel_for(person: Person) -> str:
    if person.has_telegram:
        return "telegram"
    if person.phone:
        return "sms"
    if person.email:
        return "email"
    raise PrecheckError(f"У {person.name} нет канала связи.")


def chat_link(business_id: str, person_id: str) -> str:
    return f"https://dry-run.invalid/ranshe/chat/{business_id}-{person_id}"


class DeliveryLog:
    """Dry-run unless a Telegram token and chat id are both present. SMS and email stay dry-run."""

    def __init__(self, env, transport=None):
        self.env = env
        self.transport = transport
        self.records: list[tuple[str, str, str, str]] = []

    def telegram(self, business_name: str, person: Person, text: str) -> str:
        token = self.env.get("TELEGRAM_BOT_TOKEN", "").strip()
        chat_id = self.env.get("TELEGRAM_CHAT_ID", "").strip()
        if not token or not chat_id:
            self.records.append(("telegram", "dry-run", person.id, text))
            return "dry-run"
        wire = f"[{business_name} / {person.name}]\n{text}"
        self._post_telegram(token, chat_id, wire)
        self.records.append(("telegram", "telegram", person.id, text))
        return "telegram"

    def mail(self, channel: str, person: Person, text: str) -> str:
        self.records.append((channel, "dry-run", person.id, text))
        return "dry-run"

    def web(self, person: Person, text: str) -> str:
        self.records.append(("web-chat", "dry-run", person.id, text))
        return "web-chat"

    def _post_telegram(self, token: str, chat_id: str, text: str) -> None:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        body = json.dumps({"chat_id": chat_id, "text": text}, ensure_ascii=False).encode("utf-8")
        result = self._post(url, {"Content-Type": "application/json"}, body, 30)
        raw = result.body.decode("utf-8", "replace").replace(token, "[redacted]")
        try:
            payload = json.loads(result.body.decode("utf-8"))
        except json.JSONDecodeError as error:
            raise PrecheckError(f"Telegram вернул не JSON: {raw[:300]}") from error
        if result.status >= 400 or not payload.get("ok"):
            description = str(payload.get("description") or result.status).replace(token, "[redacted]")
            raise PrecheckError(f"Telegram не принял сообщение: {description}")

    def _post(self, url, headers, body, timeout):
        if self.transport is not None:
            return self.transport(url, headers, body, timeout)
        from ranshe import http

        return http.urllib_post(url, headers, body, timeout)


class Conversation:
    def __init__(self, business_id: str, business_name: str, person: Person, log: DeliveryLog):
        self.person = person
        self.business_name = business_name
        self.channel = channel_for(person)
        self.link = None if self.channel == "telegram" else chat_link(business_id, person.id)
        self.log = log
        self._link_sent = False
        self.lines: list[tuple[str, str, str]] = []

    def agent(self, text: str) -> tuple[str, str]:
        if self.channel == "telegram":
            mode = self.log.telegram(self.business_name, self.person, text)
            delivered = text
        elif not self._link_sent:
            delivered = f"{text}\n\nДиалог в веб-чате: {self.link}"
            mode = self.log.mail(self.channel, self.person, delivered)
            self._link_sent = True
        else:
            delivered = text
            mode = self.log.web(self.person, text)
        self.lines.append(("agent", delivered, mode))
        return mode, delivered

    def client(self, text: str) -> None:
        self.lines.append(("client", text, "script"))
