# Per-box local command run after every successful ensure (e.g. restart a service a rebuild wiped).
# Exports parse and run_hook; shells out only through rbox.runner so tests can substitute it.
import sys

from rbox import runner

HOOK_TIMEOUT = 600.0
NODE = "{node}"


def parse(raw: object) -> tuple[str, ...]:
    """Validate an `after_ensure` argv: a non-empty list of non-empty strings."""
    if not isinstance(raw, list) or not raw or not all(isinstance(a, str) and a for a in raw):
        raise ValueError("after_ensure must be a non-empty list of non-empty strings")
    return tuple(raw)


def argv_for(hook: tuple[str, ...], node: str) -> list[str]:
    return [part.replace(NODE, node) for part in hook]


def run_hook(name: str, hook: tuple[str, ...], node: str) -> bool:
    """Run the hook locally. A failure warns and never fails ensure: the box is still usable."""
    if not hook:
        return True
    argv = argv_for(hook, node)
    try:
        result = runner.run(argv, timeout=HOOK_TIMEOUT)
    except runner.CommandTimeout as error:
        print(f"rbox: warning: {name} after_ensure timed out: {error}", file=sys.stderr)
        return False
    except OSError as error:
        print(f"rbox: warning: {name} after_ensure could not start: {error}", file=sys.stderr)
        return False
    output = (result.stdout + result.stderr).decode(errors="replace").strip()
    if result.code:
        tail = "\n".join(output.splitlines()[-10:])
        print(f"rbox: warning: {name} after_ensure exited {result.code}\n{tail}", file=sys.stderr)
        return False
    last = output.splitlines()[-1] if output else "ok"
    print(f"{name}: after_ensure: {last}")
    return True
