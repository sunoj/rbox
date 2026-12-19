# Server-side predecessor discovery and in-place fleet definition replacement.
# All HiBoss commands use rbox.runner; documents and CAS fields use stdlib JSON.
import hashlib
import json
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

from rbox import runner

REPLACEABLE = {"catalogId", "catalogVersion", "spec", "stateSchema", "initialState"}
CONFLICTS = ("revision_conflict", "fenced_epoch", "state_conflict")


def sweep(panel_id: str, task_key: str) -> None:
    cursor = None
    try:
        while True:
            command = ["hiboss", "panel", "list", "--json"]
            if cursor:
                command += ["--cursor", cursor]
            page = json.loads(runner.run(command).check().stdout)
            for panel in page["panels"]:
                if (panel.get("taskKey") != task_key or panel.get("panelId") == panel_id
                        or panel.get("lifecycle", {}).get("taskState") != "running"):
                    continue
                try:
                    runner.run(["hiboss", "panel", "complete", panel["panelId"], "--title",
                                "Superseded", "--message", f"Superseded by {panel_id}."]).check()
                except Exception as error:
                    print(f"rbox panel: predecessor completion failed ({type(error).__name__})",
                          file=sys.stderr)
            cursor = page["nextCursor"]
            if cursor is None:
                return
    except Exception as error:
        print(f"rbox panel: sweep failed ({type(error).__name__})", file=sys.stderr)


def compatible(document: dict[str, object], previous: dict[str, object]) -> bool:
    immutable = {key: value for key, value in document.items() if key not in REPLACEABLE}
    return immutable == {key: value for key, value in previous.items() if key not in REPLACEABLE}


def recover(panel: dict[str, object], fingerprint: object) -> dict[str, object] | None:
    """Use the old hash to distinguish a declared session from a server-assigned one."""
    definition = panel.get("definition", panel)
    lifecycle = panel.get("lifecycle")
    if not isinstance(definition, dict) or not isinstance(lifecycle, dict):
        return None
    prior = {key: definition[key] for key in REPLACEABLE - {"initialState"} if key in definition}
    prior.update({"protocolVersion": definition.get("protocolVersion", 2),
                  "title": panel.get("title"), "taskKey": panel.get("taskKey"),
                  "lifecycle": {key: lifecycle[key] for key in
                                ("mode", "expectedUpdateIntervalSeconds", "initialVisibilitySeconds") if key in lifecycle}})
    for explicit_session in (False, True):
        if explicit_session:
            prior["sessionId"] = panel.get("sessionId")
        digest = hashlib.sha256(json.dumps(prior, sort_keys=True).encode()).hexdigest()
        if digest == fingerprint:
            return prior
    return None


def command(document: dict[str, object], panel: dict[str, object],
            state: dict[str, object], now: float) -> dict[str, object]:
    lease = state.get("leaseExpiresAt")
    live = isinstance(lease, str) and datetime.fromisoformat(lease.replace("Z", "+00:00")).timestamp() > now
    return {"protocolVersion": 2, "expectedMetadataVersion": panel["metadataVersion"],
            "expectedDefinitionRevision": panel["definitionRevision"],
            "expectedEpoch": state["epoch"] if live else None,
            "expectedState": {"epoch": state["epoch"], "sequence": state["sequence"]},
            **{key: document[key] for key in REPLACEABLE}}


def replace(panel_id: str, document: dict[str, object], fingerprint: str,
            previous: object, old_fingerprint: object, now: float) -> bool:
    if isinstance(previous, dict) and not compatible(document, previous):
        return False
    started = time.monotonic()
    for attempt in range(2):
        try:
            panel = json.loads(runner.run(["hiboss", "panel", "show", panel_id, "--json"]).check().stdout)
            if not isinstance(previous, dict):
                previous = recover(panel, old_fingerprint)
            if not isinstance(previous, dict) or not compatible(document, previous):
                return False
            state = json.loads(runner.run(["hiboss", "panel", "state", panel_id]).check().stdout)
            body = command(document, panel, state, now + time.monotonic() - started)
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "definition.json"
                path.write_text(json.dumps(body, allow_nan=False))
                runner.run(["hiboss", "panel", "definition", "--idempotency-key",
                            f"{panel_id}-r{panel['definitionRevision']}-{fingerprint}",
                            panel_id, str(path)]).check()
            return True
        except RuntimeError as error:
            if "panel_ended" in str(error):
                return False
            if attempt or not any(fault in str(error) for fault in CONFLICTS):
                raise
    return False
