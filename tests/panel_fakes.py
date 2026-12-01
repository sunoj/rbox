# Stateful fake HiBoss CLI for fleet definition and predecessor regressions.
# Records commands and JSON bodies without calling external processes.
import copy
import json
from pathlib import Path

from rbox import runner


def card(identifier: str, key: str, state: str = "running") -> dict[str, object]:
    return {"panelId": identifier, "taskKey": key, "lifecycle": {"taskState": state}}


class Panels:
    def __init__(self, document: dict[str, object]) -> None:
        self.document = copy.deepcopy(document)
        self.calls: list[list[str]] = []
        self.bodies: list[dict[str, object]] = []
        self.pages: list[list[dict[str, object]]] = [[]]
        self.faults: list[str] = []
        self.fail_complete: set[str] = set()
        self.state: dict[str, object] = {"epoch": "epoch-a", "sequence": 7, "leaseExpiresAt": None}
        self.revision = 3
        self.successful: dict[str, dict[str, object]] = {}

    def run(self, argv: list[str], **kwargs: object) -> runner.Result:
        self.calls.append(argv)
        action = argv[2]
        result: dict[str, object] = {}
        if action == "show":
            result = {**self.document, "metadataVersion": 4, "definitionRevision": self.revision}
            result["definition"] = {key: result.pop(key) for key in
                                    ("protocolVersion", "catalogId", "catalogVersion", "spec",
                                     "stateSchema", "initialState")}
        elif action == "state":
            result = self.state
        elif action == "definition":
            body = json.loads(Path(argv[-1]).read_text())
            self.bodies.append(body)
            key = argv[4]
            if key in self.successful:
                return (runner.Result(0, b"{}") if self.successful[key] == body else
                        runner.Result(1, stderr=b"idempotency_conflict"))
            if self.faults:
                fault = self.faults.pop(0)
                if fault == "revision_conflict":
                    self.revision += 1
                return runner.Result(1, stderr=fault.encode())
            self.successful[key] = copy.deepcopy(body)
            self.revision += 1
            self.document.update({key: value for key, value in body.items()
                                  if key in self.document})
        elif action == "publish":
            self.document = json.loads(Path(argv[3]).read_text())
            result = {"panelId": "panel-new"}
        elif action == "list":
            page = int(argv[-1]) if "--cursor" in argv else 0
            result = {"panels": self.pages[page],
                      "nextCursor": str(page + 1) if page + 1 < len(self.pages) else None}
        elif action == "complete" and argv[3] in self.fail_complete:
            return runner.Result(1, stderr=b"synthetic-private-value")
        return runner.Result(0, json.dumps(result).encode())

    def actions(self, action: str) -> list[list[str]]:
        return [argv for argv in self.calls if argv[2] == action]
