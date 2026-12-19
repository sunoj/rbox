# Long-running fleet publisher and opt-in service installation (macOS LaunchAgent, Linux systemd user unit).
# Exports main; depends on panel view/publisher, configuration and the runner seam.
import argparse
import fcntl
import json
import os
import plistlib
import shlex
import sys
import time
from pathlib import Path

from rbox import config, fleet, runner
from rbox.panel.publisher import Publisher
from rbox.panel.view import observation

BIN = Path(__file__).resolve().parents[2] / "bin"
LABEL = "com.rbox.panel"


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


def arguments(interval: int, session: str | None) -> list[str]:
    command = [sys.executable, str(BIN / "rbox-panel"), "--interval", str(interval)]
    return command + ["--session-id", session] if session else command


def environment() -> dict[str, str]:
    keys = ("RBOX_CONFIG", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "HIBOSS_PROJECT_DIR", "HIBOSS_PROFILE")
    values = {key: os.environ[key] for key in keys if key in os.environ}
    values["PATH"] = os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin")
    return values


def install(interval: int, session: str | None) -> Path:
    if sys.platform.startswith("linux"):
        return install_systemd(interval, session)
    home = Path.home()
    directory = home / ".rbox"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    path.parent.mkdir(parents=True, exist_ok=True)
    document = plistlib.loads(path.read_bytes()) if path.exists() else {}
    document.update({"Label": LABEL, "ProgramArguments": arguments(interval, session), "KeepAlive": True,
                     "WorkingDirectory": str(BIN.parent), "EnvironmentVariables": environment(),
                     "StandardOutPath": str(directory / "panel.log"),
                     "StandardErrorPath": str(directory / "panel.log")})
    path.write_bytes(plistlib.dumps(document, sort_keys=False))
    print(f"launchctl bootstrap gui/{os.getuid()} {shlex.quote(str(path))}")
    return path


def install_systemd(interval: int, session: str | None) -> Path:
    """A user unit that restarts after a minute, not at once, so a fault cannot spin."""
    directory = Path.home() / ".rbox"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = Path.home() / ".config/systemd/user/rbox-panel.service"
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["[Unit]", "Description=rbox fleet card publisher", "",
             "[Service]", f"ExecStart={shlex.join(arguments(interval, session))}",
             f"WorkingDirectory={BIN.parent}", "Restart=always", "RestartSec=60",
             *(f"Environment={shlex.quote(f'{key}={value}')}" for key, value in environment().items()),
             f"StandardOutput=append:{directory / 'panel.log'}",
             f"StandardError=append:{directory / 'panel.log'}", "",
             "[Install]", "WantedBy=default.target", ""]
    path.write_text("\n".join(lines))
    print("systemctl --user daemon-reload && systemctl --user enable --now rbox-panel.service")
    return path


def cycle(publisher: Publisher) -> None:
    boxes = config.load()
    task = observation(snapshot(boxes), publisher.trends())
    publisher.observe(task, [box.name for box in boxes])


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
            if args.action == "once":
                cycle(publisher)
                return 0
            while True:
                started = time.monotonic()
                try:
                    cycle(publisher)
                except (OSError, ValueError, RuntimeError) as error:
                    # Exiting would let launchd restart at once; retry on the next interval.
                    print(f"rbox-panel: {error}", file=sys.stderr)
                time.sleep(max(0, args.interval - (time.monotonic() - started)))
    except (OSError, ValueError, RuntimeError) as error:
        print(f"rbox-panel: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130
