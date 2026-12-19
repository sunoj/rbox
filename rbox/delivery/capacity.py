# Bounded receiver pressure cleanup using the existing confined terminal-task cleaners.
# Bundles current helpers so admission also works with older frozen runtimes.
import os
import signal
import runpy
import subprocess
import sys
from pathlib import Path

if __name__ != "__main__":
    from rbox.scheduling.space import inode_note, usable_bytes


CLEANUP_TIMEOUT = 30


def imports(runtime: Path) -> None:
    sys.path.insert(0, str(runtime))


def capacity_source() -> str:
    scheduling = Path(__file__).parents[1] / "scheduling"
    source = "".join(runpy.run_path(str(scheduling / name))["bundle"]()
                     for name in ("deletion.py", "space.py"))
    source += "clean = types.ModuleType('rbox.clean')\nclean.__path__ = []\n"
    source += "sys.modules[clean.__name__] = clean\n"
    for name in ("task_work", "inputs"):
        body = (Path(__file__).parents[1] / "clean" / f"{name}.py").read_text()
        source += (f"module = types.ModuleType('rbox.clean.{name}')\n"
                   f"sys.modules[module.__name__] = module\nclean.{name} = module\n"
                   f"exec({body!r}, module.__dict__)\n")
    return source + '''
import shutil
import signal
import time
from pathlib import Path
signal.alarm(30)
deadline = time.monotonic() + 25
root = Path(sys.argv[1])
floor = int(sys.argv[2])
from contextlib import closing
from rbox.scheduling.space import capped
try:
    clean.task_work.regular(root, root / 'inbox/tasks.sqlite')
except FileNotFoundError:
    print('rbox: capacity cleanup skipped: no task journal yet', file=sys.stderr)
    sys.exit(0)  # nothing terminal to reclaim
with closing(clean.task_work.sqlite3.connect(
        (root / 'inbox/tasks.sqlite').as_uri() + '?mode=ro', uri=True)) as database:
    protected = tuple(root / 'task-work' / key for key, spec in
                      database.execute("SELECT id,spec FROM tasks WHERE state != 'CANCELLED'")
                      if clean.task_work.json.loads(spec).get('outputs'))
def enough(freed):
    return time.monotonic() >= deadline or capped(shutil.disk_usage(root).free, root) >= floor
if not enough(0):
    clean.task_work.clean(root, float('inf'), '', False, '', stop=enough, protected=protected)
if not enough(0):
    inputs = tuple(root / 'inbox/objects' / path.name / 'input' for path in protected)
    clean.inputs.clean(root, float('inf'), '', False, '', stop=enough, protected=inputs)
'''


def staging_capacity(root: Path, size: int) -> None:
    if usable_bytes(root) < size * 4 + 8 * 1024 ** 2:
        raise ValueError(f"Insufficient task staging capacity{inode_note(root)}")


def result_capacity(root: Path, floor: int, source: str) -> None:
    if usable_bytes(root) < floor:
        try:
            with subprocess.Popen([sys.executable, '-I', '-c', source, str(root.parent), str(floor)],
                                  stdout=subprocess.DEVNULL, stderr=sys.stderr,
                                  start_new_session=True) as child:
                try:
                    child.wait(timeout=CLEANUP_TIMEOUT)
                except subprocess.TimeoutExpired:
                    os.killpg(child.pid, signal.SIGKILL)
                    child.wait()
        except OSError:
            pass
    free = usable_bytes(root)
    if free < floor:
        raise ValueError(f"Insufficient task result capacity: {free} bytes free; "
                         f"requires {floor} bytes{inode_note(root)}")
