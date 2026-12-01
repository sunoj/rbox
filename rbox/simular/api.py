# Read-only Simular MCP discovery with a private bearer key and no redirects.
# Exports Client; maps box_list to stable provider identities using stdlib urllib.
import json
from datetime import datetime, timezone
from http.client import HTTPException
from pathlib import Path
from urllib import error, request

from rbox.resolver import Peer
from rbox.simular.settings import load_key

URL = "https://mcp.box.simular.ai/mcp"
ONLINE = frozenset({"running", "starting", "hibernating", "hibernated", "absent"})


class NoRedirect(request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:
        return None


OPENER = request.build_opener(NoRedirect)


def decode(data: bytes) -> dict[str, object]:
    try:
        lines = [line[5:].strip() for line in data.splitlines() if line.startswith(b"data:")]
        raw = json.loads(lines[-1] if lines else data)
        if not isinstance(raw, dict) or "error" in raw:
            raise ValueError
        return raw
    except (ValueError, UnicodeError):
        raise ValueError("Invalid Simular MCP response") from None


class Client:
    def __init__(self, key_file: Path) -> None:
        self.headers = {"Authorization": "Bearer " + load_key(key_file),
                        "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream"}

    def call(self, method: str, params: dict[str, object], ident: int | None) -> dict[str, object]:
        body: dict[str, object] = {"jsonrpc": "2.0", "method": method, "params": params}
        if ident is not None:
            body["id"] = ident
        try:
            req = request.Request(URL, data=json.dumps(body).encode(), headers=self.headers)
            with OPENER.open(req, timeout=15) as response:
                session = response.headers.get("Mcp-Session-Id")
                if session:
                    self.headers["Mcp-Session-Id"] = session
                data = response.read()
            return decode(data) if ident is not None else {}
        except error.HTTPError as failure:
            failure.close()
            raise RuntimeError("Simular MCP request failed") from None
        except (OSError, ValueError, HTTPException):
            raise RuntimeError("Simular MCP request failed") from None

    def boxes(self) -> list[object]:
        self.call("initialize", {"protocolVersion": "2024-11-05", "capabilities": {},
                  "clientInfo": {"name": "rbox", "version": "1"}}, 1)
        if "Mcp-Session-Id" not in self.headers:
            raise RuntimeError("Simular MCP session missing")
        self.call("notifications/initialized", {}, None)
        raw = self.call("tools/call", {"name": "box_list", "arguments": {}}, 2).get("result")
        try:
            if not isinstance(raw, dict) or raw.get("isError"):
                raise ValueError
            content = raw.get("structuredContent")
            if content is None:
                content = json.loads(raw["content"][0]["text"])
            boxes = content.get("boxes") if isinstance(content, dict) else None
            if not isinstance(boxes, list):
                raise ValueError
            return boxes
        except (ValueError, KeyError, TypeError, IndexError):
            raise RuntimeError("Invalid Simular box_list response") from None

    def peer(self, name: str, machine: str) -> Peer:
        for item in self.boxes():
            if isinstance(item, dict) and item.get("box_id") == machine:
                state = item.get("state")
                if not isinstance(state, str):
                    raise RuntimeError("Invalid Simular box state")
                return Peer((machine, ""), name, "simular", "-", state.lower() in ONLINE,
                            datetime.fromtimestamp(0, timezone.utc), True, "simular", via="simular")
        raise ValueError("Simular box ID absent from box_list")
