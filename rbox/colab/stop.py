# `rbox stop BOX`: release a Colab box's runtime so it stops spending compute units.
# Uses the box's own Colab session state, which the plain Colab CLI cannot see; other boxes refuse.
from __future__ import annotations

import argparse

from rbox.config import Box


def add_command(commands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    stop = commands.add_parser("stop", help="release a Colab box's runtime (it spends compute units)")
    stop.add_argument("box")


def run(boxes: dict[str, Box], name: str) -> int:
    from rbox.colab import session
    box = boxes.get(name)
    if box is None:
        raise ValueError(f"Unknown box: {name}")
    if box.via != "colab":
        raise ValueError(f"{name} is not a Colab box; stop releases only Colab runtimes")
    with session.locked(box.name) as home:
        session.invoke(home, ["sessions"])
        if not session.endpoint(home, box.machine):
            print(f"{name}: no Colab runtime")
            return 0
        session.invoke(home, ["stop", "-s", box.machine])
        session.invoke(home, ["sessions"])
        if session.endpoint(home, box.machine):
            raise RuntimeError(f"{name}: the Colab runtime is still listed after stop")
    print(f"{name}: Colab runtime stopped")
    return 0
