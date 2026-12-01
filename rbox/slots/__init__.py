# Per-box capacity shared by attempt scheduling and lock acquisition.
# Reads the ensure-owned setting; absent settings preserve single-slot execution.
import json
from pathlib import Path


def capacity(root: Path) -> int:
    try:
        value = int((root / 'slots').read_text())
    except FileNotFoundError:
        return 1
    if value < 1:
        raise ValueError('Invalid installed slot capacity')
    return value


def repo_capacity(root: Path) -> int:
    try:
        value = int((root / 'repo_slots').read_text())
    except FileNotFoundError:
        return 1
    # The stamp components activate the opt-in capacity. A default ensure replaces them,
    # so a leftover file from the previous configuration cannot keep extra leases active.
    try:
        components = json.loads((root / 'stamp-components.json').read_text())
    except FileNotFoundError:
        components = None
    if isinstance(components, dict) and 'repo_slots' not in components:
        return 1
    if not 1 <= value <= capacity(root):
        raise ValueError('Invalid installed repository slot capacity')
    return value
