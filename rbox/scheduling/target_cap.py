# Generate target maintenance and size probes for the remote runner seam.
# Exports prepare, check and report; depends on the bundled stdlib target helper.
import shlex
from pathlib import Path

from rbox.slots.scripts import repository_source
from rbox.scheduling import deletion, space


def walk_source() -> str:
    walk = Path(__file__).with_name("target_walk.py").read_text()
    return ("walk = types.ModuleType('rbox.scheduling.target_walk')\n"
            "sys.modules[walk.__name__] = walk\n"
            "exec(" + repr(walk) + ", walk.__dict__)\n")


def source(*, numbered: bool = False) -> str:
    targets = Path(__file__).with_name("targets.py").read_text()
    if numbered:
        head, marker, tail = targets.partition('\nif __name__ == "__main__":')
        targets = (head + "\n" + repository_source() +
                   "\nfrom functools import partial\nreclaim = partial(reclaim_with_leases, reclaim)\n" +
                   marker + tail)
    return deletion.bundle() + space.bundle() + walk_source() + targets


def command(action: str, repo: str = "", cap_kib: int = 0, min_free_kib: int = 0, *,
            numbered: bool = False) -> str:
    arguments = ["python3", "-c", source(numbered=numbered), action, repo, str(cap_kib), str(min_free_kib)]
    return shlex.join(arguments) + "\n"


def prepare(repo: str, cap_kib: int, min_free_kib: int = 0, *, numbered: bool = False) -> str:
    return command("prepare", repo, cap_kib, min_free_kib, numbered=numbered)


def check(repo: str, cap_kib: int) -> str:
    return command("check", repo, cap_kib)


def report() -> str:
    return command("report")
