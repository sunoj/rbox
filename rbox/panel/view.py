# State-bound HiBoss fleet card and bounded shared-box history.
# Exports observation and publication; depends on typed fleet snapshots and stdlib.
from rbox.fleet import BoxStatus
from rbox.fleet_columns import holder_column

METRICS = [("online", "Online boxes"), ("running", "Running jobs"),
           ("waiting", "Waiting clients"), ("minFree", "Min free GiB")]


def box_state(box: BoxStatus) -> str:
    """A successful probe overrides the Online hint; other boxes show their failure outcome."""
    if not box.online and box.probe != "ok":
        return "offline"
    if box.probe != "ok":
        return box.probe
    return "busy" if box.busy or box.holder or box.jobs_running or box.waiting else "idle"


COLUMNS = [("box", "Box"), ("state", "State"), ("free", "Free GiB"), ("load", "Load"),
           ("lock", "Lock"), ("waiting", "Waiting")]


def row(box: BoxStatus) -> dict[str, object]:
    """One table row per box, keyed by column id; the Table binds its rows to state."""
    holder = box.holder
    return {"box": box.name, "state": box_state(box),
            "free": round(box.free_gib, 1) if box.free_gib is not None else "—",
            "load": f"{box.load:g}/{box.cpus}" if box.load is not None and box.cpus else "—",
            "lock": (f"{box.free_slots}/{box.slots} free · {holder_column(box)}" if box.slots is not None
                     else f"{holder.repo} · {holder.age_s}s" if holder else "free"),
            "waiting": box.waiting}


def warm(boxes: list[BoxStatus]) -> str:
    return " · ".join(f"{box.name}: {', '.join(box.warm_repos) or '—'}" for box in boxes)


def observation(boxes: list[BoxStatus], shared: str,
                history: list[float | None]) -> dict[str, object]:
    online = [box for box in boxes if box.online or box.probe == "ok"]
    states = [box_state(box) for box in online]
    idle, busy = states.count("idle"), states.count("busy")
    unreachable = len(online) - idle - busy
    ready = any(box_state(box) == "idle" and box.free_gib is not None and box.free_gib >= 10
                for box in online)
    free = [box.free_gib for box in online if box.free_gib is not None]
    sample = next((box.free_gib for box in online if box.name == shared), None)
    return {"status": "error" if not online else "success" if ready else "warning",
            "message": f"{idle} idle · {busy} busy · {unreachable} unreachable · "
                       f"{len(boxes) - len(online)} offline",
            "online": len(online), "running": sum(box.jobs_running for box in online),
            "waiting": sum(box.waiting for box in online),
            "minFree": round(min(free), 1) if free else "—",
            "rows": [row(box) for box in boxes], "warm": warm(boxes),
            "series": [*history, sample][-60:],
            "seriesLabel": f"{shared} free GiB"}


def bind(key: str) -> dict[str, str]:
    return {"$state": f"/task/{key}"}


def element(kind: str, props: dict[str, object], children: list[str] | None = None) -> dict[str, object]:
    return {"type": kind, "props": props, "children": children or []}


def schema(box_count: int) -> dict[str, object]:
    cell = {"type": ["number", "string"]}
    properties: dict[str, object] = {
        "status": {"type": "string", "enum": ["success", "warning", "error"]},
        "message": {"type": "string"}, "seriesLabel": {"type": "string"}, "warm": {"type": "string"},
        "minFree": {"type": ["number", "string"]},
        "series": {"type": "array", "items": {"type": ["number", "null"]}, "maxItems": 60},
        "rows": {"type": "array", "maxItems": box_count,
                 "items": {"type": "object", "properties": {key: cell for key, _ in COLUMNS},
                           "required": [key for key, _ in COLUMNS], "additionalProperties": False}}}
    for key in ("online", "running", "waiting"):
        properties[key] = {"type": "integer", "minimum": 0}
    return {"type": "object", "required": ["task"], "additionalProperties": False,
            "properties": {"task": {"type": "object", "properties": properties,
                                    "required": list(properties), "additionalProperties": False}}}


def publication(task: dict[str, object], names: list[str], interval: int,
                session: str | None) -> dict[str, object]:
    elements = {
        "main": element("Stack", {"direction": "vertical"},
                        ["fleet", "summary", "metrics", "disk", "boxes", "warm"]),
        # Status props and labels are literal; the live fleet line is a Metric, the per-box
        # rows bind through the Table's rowsBinding, and the warm list is a bound Text.
        "fleet": element("Status", {"label": "Fleet", "status": "active",
                                    "message": f"Watching {len(names)} boxes"}),
        "summary": element("Metric", {"label": "Fleet", "value": bind("message")}),
        "metrics": element("Grid", {"columns": 4}, [key for key, _ in METRICS]),
        "disk": element("LineChart", {"label": f"{task['seriesLabel']} (last 60 samples)",
                                      "values": bind("series"), "unit": "GiB"}),
        "boxes": element("Table", {"label": "Boxes", "rowsBinding": bind("rows"),
                                   "columns": [{"id": key, "label": label} for key, label in COLUMNS]}),
        "warm": element("Text", {"text": bind("warm"), "tone": "muted"})}
    for key, label in METRICS:
        elements[key] = element("Metric", {"label": label, "value": bind(key)})
    document: dict[str, object] = {
        "protocolVersion": 2, "taskKey": "rbox-fleet", "title": "rbox fleet",
        "catalogId": "hiboss.panel", "catalogVersion": 1,
        "lifecycle": {"mode": "run", "expectedUpdateIntervalSeconds": interval, "ttlSeconds": 86400},
        "spec": {"root": "main", "elements": elements}, "stateSchema": schema(len(names)),
        "initialState": {"task": task}}
    if session:
        document["sessionId"] = session
    return document
