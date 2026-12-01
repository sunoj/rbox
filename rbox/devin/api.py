# Minimal Devin v3 organization API client: read a session's status and post one message.
# Exports Client, Status, ApiError and transport; follows no redirects and never echoes bodies.
import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.client import HTTPException

BASE_URL = "https://api.devin.ai/v3/organizations"
TIMEOUT = 15
REASONS = {401: "unauthorized", 403: "forbidden", 404: "session not found", 409: "conflict",
           410: "session ended", 422: "invalid request", 429: "rate limited"}


class ApiError(RuntimeError):
    def __init__(self, method: str, code: int | None) -> None:
        reason = REASONS.get(code or 0, "request failed")
        super().__init__(f"Devin API {method} failed" + (f" (HTTP {code}: {reason})" if code else ""))
        self.code = code


@dataclass(frozen=True)
class Status:
    status: str
    detail: str | None


def token(value: str) -> str:
    # Status fields are printed: keep only a short identifier, never raw body text.
    return value if re.fullmatch(r"[a-z_]{1,64}", value) else "other"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


def transport(method: str, url: str, headers: dict[str, str], data: bytes | None) -> bytes:
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=TIMEOUT) as response:
            if not 200 <= response.status < 300:
                raise ApiError(method, int(response.status))
            return bytes(response.read())
    except urllib.error.HTTPError as failure:
        failure.close()
        raise ApiError(method, failure.code) from None
    except (OSError, ValueError, HTTPException):
        # Exception text can carry URLs or server data: report the method only.
        raise ApiError(method, None) from None


class Client:
    def __init__(self, org: str, key: str) -> None:
        self.org = org
        self._headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                         "Accept": "application/json"}

    def _call(self, method: str, path: str, body: dict[str, str] | None = None) -> object:
        data = json.dumps(body).encode() if body is not None else None
        raw = transport(method, f"{BASE_URL}/{self.org}/sessions/{path}", self._headers, data)
        try:
            return json.loads(raw) if raw.strip() else None
        except (ValueError, UnicodeError):
            raise ApiError(method, None) from None

    def status(self, session: str) -> Status:
        raw = self._call("GET", session)
        if not isinstance(raw, dict) or not isinstance(raw.get("status"), str):
            raise ApiError("GET", None)
        detail = raw.get("status_detail")
        return Status(token(raw["status"]), token(detail) if isinstance(detail, str) else None)

    def message(self, session: str, text: str) -> None:
        self._call("POST", f"{session}/messages", {"message": text})
