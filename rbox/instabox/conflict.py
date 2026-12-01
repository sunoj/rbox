# Classify an instabox HTTP 409 body into a provider-side reachability reason.
# Exports ProviderBusy, classify and sanitize; never echoes keys, certificates or control characters.
import json
import re
import time
from datetime import datetime, timezone

from rbox.instabox.api import ApiError

LIMIT = 200
BODY_LIMIT = 8192
MESSAGE_KEYS = ("message", "error", "detail", "title", "reason", "code")
UNTIL_KEYS = ("cooldownUntil", "cooldown_until", "availableAt", "available_at", "retryAt",
              "retry_at", "until", "resumeAt", "resume_at")
SECRET = re.compile(r"ibk_[A-Za-z0-9_-]+|ssh-[a-z0-9@.-]+ [A-Za-z0-9+/=]+|[A-Za-z0-9+/=_-]{32,}")
WHEN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]{5,15}(Z|[+-][0-9]{2}:?[0-9]{2})?")


class ProviderBusy(ApiError):
    """The machine exists but the provider refuses connections now; retry with the same task ID."""
    def __init__(self, method: str, step: str, detail: str, retry_at: float | None = None) -> None:
        super().__init__(f"instabox API {method} failed (HTTP 409): {detail}")
        self.reachability_step = step
        self.detail = detail
        self.retry_at = retry_at


def sanitize(value: str) -> str:
    # Control characters go first: one inside a key must not split it into an unredacted suffix.
    text = "".join(" " if char.isspace() else char for char in value if char.isprintable() or char.isspace())
    text = SECRET.sub("[redacted]", text)
    text = " ".join(text.split())
    return text if len(text) <= LIMIT else text[:LIMIT - 3] + "..."


def message(raw: object) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        for key in MESSAGE_KEYS:
            found = message(raw.get(key))
            if found:
                return found
    return ""


def until(raw: object, header: str | None) -> str:
    if isinstance(raw, dict):
        nested = raw.get("error")
        for key in UNTIL_KEYS:
            value = raw.get(key)
            if isinstance(value, str) and WHEN.fullmatch(value):
                return value
        if isinstance(nested, dict):
            return until(nested, header)
    if header and re.fullmatch(r"[0-9]{1,6}", header.strip()):
        return f"retry after {header.strip()}s"
    return ""


def epoch(when: str) -> float | None:
    """The wall-clock time a parsed until-time or Retry-After names, or None."""
    if when.startswith("retry after "):
        return time.time() + int(when.removeprefix("retry after ").rstrip("s"))
    try:
        moment = datetime.fromisoformat(when.replace("Z", "+00:00")) if when else None
    except ValueError:
        return None
    if moment is not None and moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp() if moment else None


def classify(body: bytes, retry_after: str | None = None) -> tuple[str, str, float | None]:
    """Return (step, detail, retry_at): "cooldown" when the body says so, otherwise "busy"."""
    text = body[:BODY_LIMIT].decode("utf-8", errors="replace")
    try:
        raw: object = json.loads(text)
    except ValueError:
        raw = text
    said = message(raw)
    when = until(raw, retry_after)
    if not when:
        stamp = WHEN.search(said)
        when = stamp.group(0) if stamp else ""
    cooling = re.search(r"cool(ing)?[ _-]?down", f"{said} {json.dumps(raw)}"[:BODY_LIMIT], re.IGNORECASE)
    if cooling:
        lead = ("cooling down until " + when) if when and not when.startswith("retry") else (
            "cooling down" + (f"; {when}" if when else ""))
        detail = lead + (f": {said}" if said else "")
        return "cooldown", sanitize(detail), epoch(when)
    detail = "busy" + (f" ({when})" if when else "") + (f": {said}" if said else "")
    return "busy", sanitize(detail), epoch(when)
