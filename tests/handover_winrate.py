"""How often does a donna 1.1.0 listener win the microphone from the one that
was meant to get it?

    uv run python tests/handover_winrate.py

Not part of the suite: it takes minutes and its result is a rate, not a pass.
Real listeners on a recording of silence with a stand-in speech server, against
stand-ins that try the lock every 2.0 s as 1.1.0 does. A poller that wins lets
go at once, so the run goes on. Two cases are counted:

* handover: the holder is new and `ears resume` names a waiting listener;
* release: an old holder's process exits while the named listener is waiting.

Everything happens in a private DONNA_HOME.
"""

from __future__ import annotations

import argparse
import os
import random
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin" / "lib"))

from donna_ears import config, grant  # noqa: E402
from handover_stand_ins import POLL_S  # noqa: E402
from handover_world import World, wait_for  # noqa: E402


def granted_to(session) -> None:
    grant.write(session.process.pid, session.name)


def wins(world: World, pollers: set[int]) -> int:
    return sum(1 for pid, event in world.events() if event == "won" and pid in pollers)


def handovers(world: World, sessions: list, pollers: set[int], count: int) -> tuple[int, float]:
    holder = sessions[0]
    before, slowest = wins(world, pollers), 0.0
    for _ in range(count):
        target = random.choice([item for item in sessions if item is not holder])
        for item in sessions:
            if item is not holder:
                item.queued()
        time.sleep(random.random() * 0.2)  # no fixed relation to the pollers
        began = time.monotonic()
        granted_to(target)
        wait_for(lambda: target.status == "listening", 30, "the handover")
        slowest = max(slowest, time.monotonic() - began)
        holder = target
    return wins(world, pollers) - before, slowest


def releases(world: World, target, pollers: set[int], count: int) -> int:
    """Wins counted only from the old holder's exit until the target listens."""
    won = 0
    for number in range(count):
        old = world.session(f"old-{number}").old_holder()
        target.listen()
        target.queued()
        granted_to(target)
        time.sleep(random.random() * POLL_S)  # any phase of the pollers
        before = wins(world, pollers)
        old.stop()  # its process exits and the kernel releases the lock
        wait_for(lambda: target.status == "listening", 30, "the target to take over")
        won += wins(world, pollers) - before
        target.stop()
        old.claude.kill()
        old.claude.wait()
    return won


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--handovers", type=int, default=300)
    parser.add_argument("--releases", type=int, default=200)
    parser.add_argument("--pollers", type=int, default=10)
    parser.add_argument("--listeners", type=int, default=5, help="new ones, the holder included")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="donna-winrate-") as root:
        os.environ["DONNA_HOME"] = str(Path(root) / "donna")
        for name in [item for item in os.environ if item.startswith("EARS_")]:
            del os.environ[name]
        config.ensure_dirs()

        world = World(Path(root))
        try:
            sessions = [world.session("session-0").listen()]
            sessions[0].wait("listening")
            for number in range(1, args.listeners):
                sessions.append(world.session(f"session-{number}").listen())
                sessions[-1].queued()
            pollers = set(world.pollers(args.pollers, keep=False))
            won, slowest = handovers(world, sessions, pollers, args.handovers)
            print(
                f"handover: pollers won {won} times in {args.handovers} "
                f"({args.pollers} pollers every {POLL_S}s, {args.listeners} new listeners); "
                f"slowest handover {slowest:.2f}s; most devices open at once "
                f"{world.most_devices_open_at_once()}"
            )
            for session in sessions:
                session.stop()
            wait_for(lambda: not config.listeners(), 30, "the listeners to stop")

            target = world.session("target")
            won = releases(world, target, pollers, args.releases)
            print(
                f"release: pollers won {won} times in {args.releases} "
                f"({args.pollers} pollers every {POLL_S}s)"
            )
        finally:
            world.close()


if __name__ == "__main__":
    main()
