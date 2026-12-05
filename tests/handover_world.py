"""Several Claude Code sessions sharing one DONNA_HOME, each a real process.

Every session has its own stand-in for the ``claude`` process, so ``ears`` run
"in" that session finds that session's listener and no other.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import wave
from pathlib import Path

from donna_ears import config

REPO = Path(__file__).resolve().parents[1]
STAND_INS = str(REPO / "tests" / "handover_stand_ins.py")
EARS = str(REPO / "plugin" / "lib" / "ears.py")


def silence(path: Path, seconds: float = 1.0) -> Path:
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"\0\0" * int(16000 * seconds))
    return path


def wait_for(predicate, timeout: float, what: str):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        time.sleep(0.05)


class Session:
    """One Claude Code session and its listener."""

    def __init__(self, world: World, name: str) -> None:
        self.world = world
        self.name = name
        self.claude = world.spawn([sys.executable, "-c", "import time; time.sleep(900)"])
        self.process: subprocess.Popen | None = None
        self.settings: dict[str, str] = {}  # this session's environment alone

    @property
    def env(self) -> dict:
        env = {k: v for k, v in os.environ.items() if not k.startswith("EARS_")}
        env.update(CLAUDE_PID=str(self.claude.pid), CLAUDE_CODE_SESSION_ID=self.name)
        env.pop("CLAUDE_CODE_SESSION_ATTENDED", None)
        env.update(self.world.settings)
        env.update(self.settings)
        return env

    def listen(self, wav: Path | None = None) -> Session:
        self.process = self.world.spawn(
            [sys.executable, STAND_INS, "listener", str(wav or self.world.wav), self.world.journal],
            env=self.env,
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        return self

    def old_holder(self) -> Session:
        self.process = self.world.spawn(
            [sys.executable, STAND_INS, "old-holder", self.world.journal], env=self.env
        )
        wait_for(lambda: self.events("holding"), 20, f"{self.name} to hold the lock")
        return self

    def ears(self, *argv: str) -> subprocess.CompletedProcess:
        """``ears ...`` as this session runs it."""
        return subprocess.run(
            [sys.executable, EARS, *argv],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=30,
        )

    def state(self) -> dict:
        return config.read_json(config.state_path(self.process.pid))

    @property
    def status(self) -> str:
        return str(self.state().get("status", ""))

    def wait(self, status: str, timeout: float = 20.0) -> None:
        wait_for(lambda: self.status == status, timeout, f"{self.name} to be {status}")

    def queued(self) -> None:
        """Wait until the listener is blocked on the microphone lock."""
        wait_for(lambda: self.state().get("queued"), 20, f"{self.name} to queue")
        time.sleep(0.2)  # the state is written just before the call that blocks

    def events(self, event: str | None = None) -> list[str]:
        found = [e for pid, e in self.world.events() if pid == self.process.pid]
        return [e for e in found if event is None or e == event]

    def stop(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGTERM)
            self.process.wait(timeout=15)


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.wav = silence(tmp_path / "silence.wav")
        self.journal = str(tmp_path / "journal")
        self.settings: dict[str, str] = {}
        self._processes: list[subprocess.Popen] = []

    def spawn(self, argv: list[str], **options) -> subprocess.Popen:
        options.setdefault("stderr", subprocess.DEVNULL)
        process = subprocess.Popen(argv, **options)
        self._processes.append(process)
        return process

    def session(self, name: str) -> Session:
        return Session(self, name)

    def pollers(self, count: int, keep: bool = True) -> list[int]:
        before = len([1 for _, event in self.events() if event == "polling"])
        started = [
            self.spawn(
                [sys.executable, STAND_INS, "poller", self.journal, "keep" if keep else "release"]
            ).pid
            for _ in range(count)
        ]
        wait_for(
            lambda: [e for _, e in self.events()].count("polling") >= before + count,
            30,
            "the old pollers to start",
        )
        return started

    def events(self) -> list[tuple[int, str]]:
        try:
            lines = Path(self.journal).read_text().splitlines()
        except OSError:
            return []
        return [(int(line.split()[0]), line.split()[1]) for line in lines]

    def most_devices_open_at_once(self) -> int:
        open_now: set[int] = set()
        most = 0
        for pid, event in self.events():
            if event == "open":
                open_now.add(pid)
                most = max(most, len(open_now))
            elif event == "close":
                open_now.discard(pid)
        return most

    def close(self) -> None:
        for process in reversed(self._processes):
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
        for process in self._processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            if process.stdout:
                process.stdout.close()
