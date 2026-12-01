# Durable store identity and launch markers for acceptance and missing-task diagnostics.
# Uses atomic private files and stdlib only; also inlined into the standalone receiver.
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from rbox.tasks.model import Record

if __name__ != "__main__":
    from rbox.store_identity import store_instance

LAUNCH_PATH = Path("/run/agent-store-fuse/launch-id")


def store_markers(database: Path, launch_path: Path = LAUNCH_PATH, *,
                  read_only: bool = False) -> dict[str, object]:
    try:
        launch = launch_path.read_text().strip()
    except FileNotFoundError:
        launch = ""
    return {"instance": store_instance(database, create=not read_only) if database.is_file() else "",
            "launch": launch}


def missing_detail(record: "Record", raw: dict[str, object]) -> str:
    detail = "Original task is missing; command was not rerun"
    launch, instance, owner = raw.get("launch", ""), raw.get("instance", ""), raw.get("seq_owner", "")
    if record.launch and isinstance(launch, str) and launch != record.launch:
        detail = (f"box rolled back after acceptance (launch {record.launch} -> {launch}); "
                  "command was not rerun")
    elif record.instance and isinstance(instance, str) and instance != record.instance:
        detail = "box task store replaced after acceptance (instance changed); command was not rerun"
    elif record.seq is not None and isinstance(owner, str) and owner and owner != record.spec.id:
        detail = (f"box state diverged (fork or rollback): seq {record.seq} now belongs to task {owner}; "
                  "command was not rerun")
    return detail + "; re-verifying with a fresh submit is the operator's decision"
