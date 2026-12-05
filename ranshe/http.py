"""Small JSON POST helper. Callers pass timeouts and never log secrets."""

from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from ranshe.errors import PrecheckError


@dataclass(frozen=True)
class HttpResult:
    status: int
    headers: dict[str, str]
    body: bytes


def header(headers: dict[str, str], name: str) -> str | None:
    folded = name.lower()
    for key, value in headers.items():
        if key.lower() == folded:
            return value
    return None


def _header_map(raw) -> dict[str, str]:
    return {key: value for key, value in raw.items()}


def urllib_post(url: str, headers: dict[str, str], body: bytes, timeout: float, *, opener=None) -> HttpResult:
    request_headers = {"User-Agent": "ranshe-precheck/0.1", **headers}
    request = Request(url, data=body, headers=request_headers, method="POST")
    try:
        open_request = opener.open if opener is not None else urlopen
        with open_request(request, timeout=timeout) as response:
            return HttpResult(response.status, _header_map(response.headers), response.read())
    except HTTPError as error:
        return HttpResult(error.code, _header_map(error.headers), error.read())
    except (URLError, TimeoutError) as error:
        raise PrecheckError("Сеть недоступна при обращении к внешнему сервису.") from error
