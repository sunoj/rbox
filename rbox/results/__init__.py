# Local result-receiver commands and completion-push feature boundary.
# Dispatches service setup and the loopback HTTP server using standard-library modules.
from __future__ import annotations

import argparse
import json


def add_commands(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = commands.add_parser("results", help="manage the local completion receiver")
    actions = parser.add_subparsers(dest="results_action", required=True)
    actions.add_parser("install", help="install the macOS receiver and private tailnet HTTPS route")
    actions.add_parser("status", help="read local receiver configuration and readiness")
    serve = actions.add_parser("serve", help="run the loopback receiver in the foreground")
    serve.add_argument("--port", type=int, default=8768)


def dispatch(args: argparse.Namespace) -> int:
    from rbox.results import server, service
    if args.results_action == "serve":
        server.serve(args.port)
        return 0
    receipt = service.install() if args.results_action == "install" else service.status()
    print(json.dumps(receipt, sort_keys=True))
    return 0
