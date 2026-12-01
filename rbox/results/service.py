# macOS receiver installation and readiness checks behind a private Tailscale HTTPS route.
# Keeps endpoint settings and launchd state outside source; never prints callback capabilities.
import json
import os
import platform
import plistlib
import sys
import time
from pathlib import Path
from threading import Event
from urllib.request import ProxyHandler, build_opener

from rbox import runner
from rbox.config import state_dir
from rbox.results.protocol import endpoint
from rbox.tasks.files import durable_write, private_directory
from rbox.tasks.model import object_json, text

PORT = 8768
HTTPS_PORT = 9443
LABEL = "net.rbox.results"
TARGET = f"http://127.0.0.1:{PORT}"


def ready() -> bool:
    try:
        with build_opener(ProxyHandler({})).open(TARGET + "/health", timeout=1) as response:
            receipt = object_json(response.read(1024))
        return receipt == {"service": "rbox-results", "ready": True}
    except Exception:
        return False


def status() -> dict[str, object]:
    path = state_dir() / "results/endpoint.json"
    url = endpoint(text(object_json(path.read_bytes()), "url")) if path.exists() else None
    return {"configured": url is not None, "ready": ready(), "endpoint": url}


def route() -> str:
    local = object_json(runner.run(["tailscale", "status", "--json"]).check().stdout)
    own = local.get("Self")
    if local.get("BackendState") != "Running" or not isinstance(own, dict):
        raise ValueError("Local Tailscale must be running")
    name = text(object_json(json.dumps(own)), "DNSName").rstrip(".")
    url = endpoint(f"https://{name}:{HTTPS_PORT}/rbox-results")
    current = object_json(runner.run(["tailscale", "serve", "status", "--json"]).check().stdout)
    tcp = current.get("TCP", {})
    web = current.get("Web", {})
    funnels = current.get("AllowFunnel", {})
    if not all(isinstance(item, dict) for item in (tcp, web, funnels)):
        raise ValueError("Unrecognized Tailscale Serve configuration")
    if isinstance(funnels, dict) and funnels.get(f"{name}:{HTTPS_PORT}"):
        raise ValueError("Result route must not be publicly exposed")
    if isinstance(tcp, dict) and str(HTTPS_PORT) in tcp:
        expected = {"Handlers": {"/": {"Proxy": TARGET}}}
        if not isinstance(web, dict) or web.get(f"{name}:{HTTPS_PORT}") != expected:
            raise ValueError("Result HTTPS port is owned by another service")
    return url


def install_agent(directory: Path) -> None:
    entry = Path.home() / ".local/bin/rbox"
    if not (entry.resolve().parents[1] / "rbox/results/server.py").is_file():
        raise ValueError("Install the committed rbox runtime before installing its receiver")
    target = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    private_directory(target.parent)
    document = {"Label": LABEL, "ProgramArguments": [sys.executable, str(entry), "results", "serve"],
                "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 5,
                "EnvironmentVariables": {"HOME": str(Path.home()),
                                         "XDG_STATE_HOME": str(state_dir().parent)},
                "StandardOutPath": str(directory / "receiver.log"),
                "StandardErrorPath": str(directory / "receiver.log")}
    durable_write(target, plistlib.dumps(document))
    domain = f"gui/{os.getuid()}"
    loaded = runner.run(["launchctl", "print", domain + "/" + LABEL])
    if loaded.code:
        runner.run(["launchctl", "bootstrap", domain, str(target)]).check()
    elif not ready():
        runner.run(["launchctl", "kickstart", domain + "/" + LABEL]).check()
    wait_ready()


def wait_ready() -> None:
    deadline = time.monotonic() + 10
    while not ready():
        if time.monotonic() >= deadline:
            raise RuntimeError("Receiver did not become ready; inspect its private receiver.log")
        Event().wait(0.2)


def restart() -> bool:
    if platform.system() != "Darwin":
        return False
    target = f"gui/{os.getuid()}/{LABEL}"
    if runner.run(["launchctl", "print", target]).code:
        return False
    runner.run(["launchctl", "kickstart", "-k", target]).check()
    wait_ready()
    return True


def expose(directory: Path) -> None:
    try:
        served = runner.run(["tailscale", "serve", "--bg", f"--https={HTTPS_PORT}", "--yes", TARGET],
                            timeout=30)
    except runner.CommandTimeout as error:
        served = error.result
    if served.code:
        output = served.stdout + served.stderr
        durable_write(directory / "serve-install.log", output)
        if b"Serve is not enabled on your tailnet" in output:
            raise RuntimeError("Tailscale Serve is disabled; enable it using the URL in the private "
                               "serve-install.log, then rerun rbox results install")
        raise RuntimeError("Private HTTPS setup failed; inspect the private serve-install.log")


def install() -> dict[str, object]:
    if platform.system() != "Darwin":
        raise ValueError("Automatic receiver installation currently requires macOS")
    url = route()
    directory = private_directory(state_dir() / "results")
    install_agent(directory)
    expose(directory)
    durable_write(directory / "endpoint.json", json.dumps({"url": url}).encode())
    return status()
