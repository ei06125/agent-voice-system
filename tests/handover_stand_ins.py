"""Processes that share one microphone lock, for the handover tests.

``listener``    the real listener on a recording, with a stand-in speech server.
``poller``      a listener of donna 1.1.0 in standby: ``try_acquire`` on
                ``mic.lock`` every 2 s, and no state file.
``old-holder``  a listener of donna 1.1.0 that has the microphone: it holds the
                lock until told to stop, and its state file has no protocol.

Everything they do with the microphone is appended to a journal, one line per
event, so a test can tell what happened in which order. Nothing here opens a
real device.
"""

from __future__ import annotations

import fcntl
import os
import random
import signal
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "plugin" / "lib"))

from donna_ears import config  # noqa: E402

HEARD = "words from the stand-in"
POLL_S = 2.0  # what 1.1.0 waits between two tries


def note(journal: str, event: str) -> None:
    fd = os.open(journal, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, f"{os.getpid()} {event}\n".encode())
    finally:
        os.close(fd)


def run_listener(wav: str, journal: str) -> None:
    from donna_ears import audio, cli, stt

    class Server:
        pid = 0

        def __init__(self, cfg, log) -> None:
            pass

        def start(self) -> None:
            note(journal, "server-start")

        def stop(self) -> None:
            note(journal, "server-stop")

        def kill(self) -> None:
            pass

        def warm_up(self) -> None:
            pass

        def transcribe(self, samples) -> tuple[str, str]:
            return HEARD, "en"

    class Source(audio.FileSource):
        opened = False

        def open(self) -> None:
            super().open()
            self.opened = True
            note(journal, "open")

        def close(self) -> None:
            if self.opened:
                self.opened = False
                note(journal, "close")

    config.PS = os.environ.get("TEST_PS") or config.PS  # to break one listener's lookups
    stt.WhisperServer = Server
    stt.model_path = lambda cfg: Path(wav)  # any file that exists
    audio.FileSource = Source
    sys.exit(cli.main(["listen", "--input-file", wav]))


def try_lock() -> int | None:
    """``FileLock.try_acquire`` as 1.1.0 had it."""
    fd = os.open(config.lock_path(), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def run_poller(journal: str, keep: bool) -> None:
    """``keep``: like 1.1.0, hold on to a lock once won. Otherwise record the
    win and let go at once, so that a measurement can go on."""
    time.sleep(random.random() * POLL_S)
    note(journal, "polling")
    while True:
        fd = try_lock()
        if fd is not None:
            note(journal, "won")
            if keep:
                signal.pause()
            os.close(fd)
        time.sleep(POLL_S)


def run_old_holder(journal: str) -> None:
    deadline = time.monotonic() + 10
    while try_lock() is None:  # a poller may have it for a moment; the fd is kept
        assert time.monotonic() < deadline, "the microphone is taken"
        time.sleep(0.01)
    path = config.state_path(os.getpid())
    config.write_json_atomic(
        path,
        {
            "pid": os.getpid(),
            "claude_pid": int(os.environ["CLAUDE_PID"]),
            "session_id": os.environ["CLAUDE_CODE_SESSION_ID"],
            "status": "listening",
        },
    )

    def leave(signum, frame) -> None:  # noqa: ARG001
        path.unlink(missing_ok=True)
        os._exit(0)  # the kernel releases the lock

    signal.signal(signal.SIGTERM, leave)
    note(journal, "holding")
    while True:
        signal.pause()


if __name__ == "__main__":
    role, *rest = sys.argv[1:]
    if role == "listener":
        run_listener(*rest)
    elif role == "poller":
        run_poller(rest[0], keep=rest[1] == "keep")
    elif role == "old-holder":
        run_old_holder(*rest)
