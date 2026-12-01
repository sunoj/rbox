# Replace a cached box card's layout in place without altering its identity or lifecycle.
# Exports fingerprint and replace; uses a caller-supplied HiBoss CLI seam and stdlib only.
import hashlib
import json
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

Call = Callable[[list[str], str | None], str]
REPLACEABLE = ("catalogId", "catalogVersion", "spec", "stateSchema", "initialState")


def fingerprint(document: object) -> str:
    if not isinstance(document, dict):
        raise ValueError("Invalid card definition")
    layout = {key: document[key] for key in REPLACEABLE if key != "initialState"}
    return hashlib.sha256(json.dumps(layout, sort_keys=True).encode()).hexdigest()


def replace(call: Call, panel_id: str, document: dict[str, object], now: float) -> None:
    panel = json.loads(call(["panel", "show", panel_id, "--json"], None))
    state = json.loads(call(["panel", "state", panel_id], None))
    lease = state.get("leaseExpiresAt")
    live = isinstance(lease, str) and datetime.fromisoformat(lease.replace("Z", "+00:00")).timestamp() > now
    body = {"protocolVersion": 2, "expectedMetadataVersion": panel["metadataVersion"],
            "expectedDefinitionRevision": panel["definitionRevision"],
            "expectedEpoch": state["epoch"] if live else None,
            "expectedState": {"epoch": state["epoch"], "sequence": state["sequence"]},
            **{key: document[key] for key in REPLACEABLE}}
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "definition.json"
        path.write_text(json.dumps(body, allow_nan=False))
        call(["panel", "definition", "--idempotency-key",
              f"{panel_id}-r{panel['definitionRevision']}-{fingerprint(document)}",
              panel_id, str(path)], None)
