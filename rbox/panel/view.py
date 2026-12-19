# State-bound HiBoss fleet card in catalog version 3: box states, trends, free disk by box
# and a typed box table. Exports observation and publication; depends on fleet snapshots.
from rbox.fleet import BoxStatus
from rbox.fleet_columns import holder_column

# Seconds the card stays in Watching after publication and after each accepted update.
VISIBILITY = 86400
# Samples kept for each fleet-wide trend across cycles.
WINDOW = 60
TRENDS = ("healthySeries", "runningSeries", "minFreeSeries")
# Free disk below this is low: such a box cannot take a typical build.
LOW_FREE_GIB = 10
# Segment id, label and tone; the table lists boxes in the same order.
SEGMENTS = [("idle", "idle", "positive"), ("busy", "busy", "active"),
            ("unreachable", "unreachable", "warning"), ("offline", "offline", "muted")]
ORDER = {key: index for index, (key, _, _) in enumerate(SEGMENTS)}
MAX_REASON = 80
# Probe labels of a box that answered but whose environment stamp this host does not confirm:
# the publishing host's own config judges the stamp, so they never make the box unreachable.
STAMP_LABELS = ("RESET:", "STALE:", "FOREIGN STAMP:")
# Warm repositories named under an idle box; the rest are counted.
WARM_SHOWN = 3


def stamp_label(box: BoxStatus) -> str:
    """RESET, STALE or FOREIGN STAMP after a completed probe: the box answered, unconfirmed stamp.

    The reset path also says FOREIGN STAMP when it cannot reach the box; only a completed
    activity probe (step "ok") is evidence of an answer.
    """
    answered = box.probe_step == "ok" and box.probe.startswith(STAMP_LABELS)
    return box.probe.split(":", 1)[0] if answered else ""


def box_state(box: BoxStatus) -> str:
    """A box that answered overrides the Online hint; a failed probe of an online box is unreachable."""
    answered = box.probe == "ok" or bool(stamp_label(box))
    if not box.online and not answered:
        return "offline"
    if not answered:
        return "unreachable"
    return "busy" if box.busy or box.holder or box.holders or box.jobs_running or box.waiting else "idle"


def reason(box: BoxStatus, state: str) -> str:
    """The muted second line: why a box is unreachable, else its stamp label before its activity."""
    if state == "unreachable":
        return box.probe[:MAX_REASON]
    return " · ".join(part for part in (stamp_label(box), activity(box, state)) if part)


def activity(box: BoxStatus, state: str) -> str:
    """What holds a busy box, or what is warm on an idle one."""
    if state == "busy":
        holder = box.holder
        lock = (f"{box.free_slots}/{box.slots} free · {holder_column(box)}" if box.slots is not None
                else f"{holder.repo} · {holder.age_s}s" if holder else f"{box.jobs_running} jobs")
        return f"{lock} · {box.waiting} waiting" if box.waiting else lock
    if state != "idle" or not box.warm_repos:
        return ""
    shown = ", ".join(box.warm_repos[:WARM_SHOWN])
    extra = len(box.warm_repos) - WARM_SHOWN
    return f"{shown} +{extra} warm" if extra > 0 else shown


def row(box: BoxStatus) -> dict[str, object]:
    """One table row per box, keyed by column id; the Table binds its rows to state."""
    state = box_state(box)
    return {"box": box.name, "state": state, "reason": reason(box, state),
            "free": round(box.free_gib, 1) if box.free_gib is not None else "—",
            "load": f"{box.load:g}/{box.cpus}" if box.load is not None and box.cpus else "—"}


def trend(trends: dict[str, list[float | None]], key: str, value: float | None) -> list[float | None]:
    return [*trends.get(key, []), value][-WINDOW:]


def observation(boxes: list[BoxStatus], trends: dict[str, list[float | None]] | None = None) -> dict[str, object]:
    trends = trends or {}
    states = [box_state(box) for box in boxes]
    counts = {key: states.count(key) for key, _, _ in SEGMENTS}
    reachable = [box for box, state in zip(boxes, states) if state in ("idle", "busy")]
    disks = sorted((round(box.free_gib, 1), box.name) for box in reachable if box.free_gib is not None)
    # A missed snapshot reaches no box at all: its trend points are gaps, not zeros.
    seen = bool(reachable)
    running = sum(box.jobs_running for box in reachable)
    lowest = disks[0] if disks else None
    return {"states": counts, "running": running,
            "runningSeries": trend(trends, "runningSeries", running if seen else None),
            "minFree": lowest[0] if lowest else "—",
            "minFreeSeries": trend(trends, "minFreeSeries", lowest[0] if lowest else None),
            "minFreeNote": f"on {lowest[1]}" if lowest else "no reachable box reports disk",
            "healthySeries": trend(trends, "healthySeries", len(reachable) if seen else None),
            "diskNames": [name for _, name in disks], "diskFree": [free for free, _ in disks],
            "rows": [row(box) for box in sorted(boxes, key=lambda box: (ORDER[box_state(box)], box.name))]}


def bind(key: str) -> dict[str, str]:
    return {"$state": f"/task/{key}"}


def element(kind: str, props: dict[str, object], children: list[str] | None = None) -> dict[str, object]:
    return {"type": kind, "props": props, "children": children or []}


def series(limit: int) -> dict[str, object]:
    return {"type": "array", "items": {"type": ["number", "null"]}, "maxItems": limit}


def schema(box_count: int) -> dict[str, object]:
    text, cell = {"type": "string"}, {"type": ["number", "string"]}
    columns = {"box": text, "state": text, "reason": text, "free": cell, "load": text}
    properties: dict[str, object] = {
        "states": {"type": "object", "additionalProperties": False, "required": [key for key, _, _ in SEGMENTS],
                   "properties": {key: {"type": "integer", "minimum": 0} for key, _, _ in SEGMENTS}},
        "running": {"type": "integer", "minimum": 0},
        "minFree": cell, "minFreeNote": text,
        **{key: series(WINDOW) for key in TRENDS},
        "diskNames": {"type": "array", "items": text, "maxItems": box_count},
        "diskFree": series(box_count),
        "rows": {"type": "array", "maxItems": box_count,
                 "items": {"type": "object", "properties": columns, "required": list(columns),
                           "additionalProperties": False}}}
    return {"type": "object", "required": ["task"], "additionalProperties": False,
            "properties": {"task": {"type": "object", "properties": properties,
                                    "required": list(properties), "additionalProperties": False}}}


def elements(box_count: int) -> dict[str, object]:
    tones = {key: tone for key, _, tone in SEGMENTS}
    return {
        "main": element("Stack", {"direction": "vertical"}, ["states", "metrics", "healthy", "disk", "boxes"]),
        "states": element("Distribution", {
            "label": "Boxes", "of": "boxes", "headline": ["idle", "busy"], "values": bind("states"),
            "segments": [{"id": key, "label": label, "tone": tone} for key, label, tone in SEGMENTS]}),
        "metrics": element("Grid", {"columns": 2}, ["running", "minFree"]),
        "running": element("Metric", {"label": "Running jobs", "value": bind("running"),
                                      "trend": bind("runningSeries")}),
        "minFree": element("Metric", {"label": "Lowest free disk", "value": bind("minFree"), "unit": "GiB",
                                      "trend": bind("minFreeSeries"), "note": bind("minFreeNote"),
                                      "tone": "warning"}),
        "healthy": element("LineChart", {"label": "Reachable boxes", "unit": "boxes", "values": bind("healthySeries"),
                                         "window": WINDOW, "min": 0, "max": max(box_count, 1)}),
        "disk": element("BarChart", {"label": "Free disk by box", "unit": "GiB", "categories": bind("diskNames"),
                                     "values": bind("diskFree"), "orientation": "horizontal", "scale": "log",
                                     "threshold": {"below": LOW_FREE_GIB, "tone": "warning"}}),
        "boxes": element("Table", {"label": "Boxes", "rowsBinding": bind("rows"), "columns": [
            {"id": "box", "label": "Box", "kind": "key"},
            {"id": "state", "label": "State", "kind": "status", "tones": tones, "detail": "reason"},
            {"id": "free", "label": "Free GiB", "kind": "number"},
            {"id": "load", "label": "Load", "kind": "text"}]})}


def publication(task: dict[str, object], names: list[str], interval: int,
                session: str | None) -> dict[str, object]:
    document: dict[str, object] = {
        "protocolVersion": 2, "taskKey": "rbox-fleet", "title": "rbox fleet",
        "catalogId": "hiboss.panel", "catalogVersion": 3,
        "lifecycle": {"mode": "run", "expectedUpdateIntervalSeconds": interval,
                      "initialVisibilitySeconds": VISIBILITY},
        "spec": {"root": "main", "tile": ["states", "running", "minFree"], "elements": elements(len(names))},
        "stateSchema": schema(len(names)), "initialState": {"task": task}}
    if session:
        document["sessionId"] = session
    return document
