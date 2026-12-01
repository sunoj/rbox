# Revalidate frozen low-trust inputs against the current box policy before delivery.
# Scans the exact archive contents; local scan context never travels to the box.
import os
import tarfile
import tempfile
from pathlib import Path

from rbox import trust
from rbox.config import Box
from rbox.tasks.model import Record


def scan_package(box: Box, record: Record, package: Path) -> None:
    if box.trust != "low":
        return
    trust.admit(box, record.spec.repo, record.spec.env, False)
    checkout = Path(os.fsdecode((package.parent / "scan-checkout").read_bytes()))
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with tarfile.open(package) as archive:
            members = archive.getmembers()
            for member in members:
                path = Path(member.name)
                if path.is_absolute() or ".." in path.parts or not (member.isfile() or member.isdir()):
                    raise ValueError("Unsafe frozen low-trust payload")
                if member.name == "callback.json" or path.name == "untracked.tar":
                    raise ValueError("Low-trust task contains forbidden inputs")
            archive.extractall(root, members=members)
        trust.scan(box, checkout, root, record.spec.command, record.spec.env)
