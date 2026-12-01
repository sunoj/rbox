# Allowlisted proxy inheritance for scrubbed remote task runtime launches.
# Exports proxy_environment; reads only the current process environment via stdlib os.
import os

PROXY_NAMES = ("http_proxy", "https_proxy", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY")


def proxy_environment() -> dict[str, str]:
    return {name: os.environ[name] for name in PROXY_NAMES if name in os.environ}
