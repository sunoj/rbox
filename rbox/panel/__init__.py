# Long-running fleet publisher and opt-in macOS LaunchAgent installation.
# Exports main; depends on panel view/publisher, configuration and the runner seam.
import argparse
import fcntl
import json
import os
import plistlib
import shlex
import sys
import time
import tomllib
from pathlib import Path

from rbox import config, fleet, runner
from rbox.panel.publisher import Publisher
from rbox.panel.view import observation

BIN = Path(__file__).resolve().parents[2] / "bin"
LABEL = "com.rbox.panel"


def shared_box(boxes: list[config.Box]) -> str:
    with config.config_path().open("rb") as stream:
        panel = tomllib.load(stream).get("panel", {})
    if not isinstance(panel, dict):
        raise ValueError("panel must be a table")
    shared = panel.get("shared_box", max(boxes, key=lambda box: box.priority).name)
    if not isinstance(shared, str) or shared not in {box.name for box in boxes}:
        raise ValueError("panel.shared_box must name a configured box")
    return shared


def snapshot(boxes: list[config.Box]) -> list[fleet.BoxStatus]:
    try:
        result = runner.run([str(BIN / "rbox"), "status", "--json"], timeout=60).check()
        value = json.loads(result.stdout)
        if not isinstance(value, dict) or not isinstance(value.get("boxes"), list):
            raise ValueError("invalid fleet snapshot")
        samples = [fleet.decode(box) for box in value["boxes"]]
        if [box.name for box in samples] != [box.name for box in boxes]:
            raise ValueError("fleet snapshot does not match configuration")
        return samples
    except (OSError, ValueError, RuntimeError) as error:
        print(f"rbox-panel: snapshot missed: {error}", file=sys.stderr)
        return [fleet.BoxStatus(box.name) for box in boxes]


def install(interval: int, session: str | None) -> Path:
    home = Path.home()
    directory = home / ".rbox"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    path.parent.mkdir(parents=True, exist_ok=True)
    arguments = [sys.executable, str(BIN / "rbox-panel"), "--interval", str(interval)]
    if session:
        arguments += ["--session-id", session]
    environment = {key: os.environ[key] for key in
                   ("RBOX_CONFIG", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "HIBOSS_PROJECT_DIR")
                   if key in os.environ}
    environment["PATH"] = os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin")
    document = plistlib.loads(path.read_bytes()) if path.exists() else {}
    document.update({"Label": LABEL, "ProgramArguments": arguments, "KeepAlive": True,
                     "WorkingDirectory": str(BIN.parent), "EnvironmentVariables": environment,
                     "StandardOutPath": str(directory / "panel.log"),
                     "StandardErrorPath": str(directory / "panel.log")})
    path.write_bytes(plistlib.dumps(document, sort_keys=False))
    print(f"launchctl bootstrap gui/{os.getuid()} {shlex.quote(str(path))}")
    return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="rbox-panel")
    parser.add_argument("action", nargs="?", choices=("once", "install"))
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--session-id", help="HiBoss session; otherwise use the CLI's resolved session")
    args = parser.parse_args(argv)
    try:
        if args.interval <= 0:
            raise ValueError("interval must be positive")
        if args.action == "install":
            install(args.interval, args.session_id)
            return 0
        directory = Path.home() / ".rbox"
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (directory / "panel.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            publisher = Publisher(directory / "panel.json", args.interval, args.session_id)
            while True:
                started = time.monotonic()
                boxes = config.load()
                shared = shared_box(boxes)
                task = observation(snapshot(boxes), shared, publisher.history(shared))
                publisher.observe(task, [box.name for box in boxes], shared)
                if args.action == "once":
                    return 0
                time.sleep(max(0, args.interval - (time.monotonic() - started)))
    except (OSError, ValueError, RuntimeError) as error:
        print(f"rbox-panel: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
