"""The key phrase: an utterance that is only the phrase runs a configured command.

Nothing here opens a microphone or runs anything real: the command is a
stand-in script that records how it was started.
"""

from __future__ import annotations

import io
import json
import logging
import os
import shlex
import signal
import subprocess
import sys
import time
import types
from pathlib import Path

import numpy as np
import pytest

from donna_ears import config, events, keyphrase, listen, owner
from donna_ears.listen import MicLock
from donna_ears.segmenter import Segment

PHRASE = "I love you 3000"


# ----------------------------------------------------------------- matching


@pytest.mark.parametrize(
    "heard",
    [
        "I love you 3000.",
        "I love you, 3,000!",
        "i love you three thousand",
        "I LOVE YOU 3000",
        "I love you 3.000",
        "I love you. 3000.",
        "I love you 3 000.",
        "I love you, three-thousand.",
        "  I  love you... 3000?  ",
    ],
)
def test_the_whole_phrase_matches_however_it_is_written(heard):
    assert keyphrase.matches(heard, PHRASE)


@pytest.mark.parametrize(
    "heard",
    [
        "I love you",
        "I love you too",
        "three thousand",
        "I love you 3000 times",
        "I love you 300",
        "I love you 30000",
        "I love you 30,000",
        "I love you thirty thousand",
        "I love you three thousand and one",
        "tell her I love you 3000",
        "I love you 3000. I love you 3000.",
        "",
    ],
)
def test_anything_more_or_less_than_the_phrase_does_not_match(heard):
    assert not keyphrase.matches(heard, PHRASE)


def test_the_configured_phrase_is_normalised_the_same_way():
    assert keyphrase.matches("I love you 3000", "I love you, three thousand!")


@pytest.mark.parametrize("phrase", ["", "   ", "?!"])
def test_an_empty_phrase_matches_nothing(phrase):
    for heard in ("", "...", "I love you 3000"):
        assert not keyphrase.matches(heard, phrase)


# ----------------------------------------------------------------- settings


def test_the_settings_have_the_documented_defaults():
    cfg = config.load()
    assert cfg["wake_phrase"] == PHRASE
    assert cfg["wake_command"] == ""
    assert cfg["wake_cooldown_s"] == 30.0


def test_an_empty_environment_value_switches_the_phrase_and_the_command_off(monkeypatch):
    config.config_path().write_text(json.dumps({"ears": {"wake_command": "/usr/bin/true"}}))
    assert config.load()["wake_command"] == "/usr/bin/true"
    monkeypatch.setenv("EARS_WAKE_PHRASE", "")
    monkeypatch.setenv("EARS_WAKE_COMMAND", "")
    cfg = config.load()
    assert cfg["wake_phrase"] == "" and cfg["wake_command"] == ""
    assert not keyphrase.matches(PHRASE, cfg["wake_phrase"])


def test_an_empty_environment_value_still_leaves_other_settings_alone(monkeypatch):
    config.config_path().write_text(json.dumps({"ears": {"language": "pt"}}))
    monkeypatch.setenv("EARS_MODEL", "")
    monkeypatch.setenv("EARS_LANGUAGE", "")
    cfg = config.load()
    assert cfg["model"] == config.DEFAULTS["model"] and cfg["language"] == "pt"


# --------------------------------------------------------- a stand-in command

# Records how it was started, then exits with the status it was given, after an
# optional wait. It writes nothing but these files.
STAND_IN = """\
import json, os, pathlib, sys, time

def is_open(fd):
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True

fds = [int(name) for name in os.listdir("/dev/fd")]
fds = sorted(fd for fd in fds if is_open(fd))  # drops the one listdir used
null = os.stat(os.devnull).st_rdev
# Names of everything, values of a few: a whole environment may hold secrets.
shown = ("PATH", "HOME", "KEPT_BY_THE_COMMAND", "UV_CACHE_DIR", "DONNA_HOME")
report = {
    "names": sorted(os.environ),
    "env": {name: os.environ[name] for name in shown if name in os.environ},
    "pid": os.getpid(),
    "sid": os.getsid(0),
    "fds": fds,
    "std_is_null": [os.fstat(fd).st_rdev == null for fd in (0, 1, 2)],
}
out = pathlib.Path(sys.argv[1])
print("stand-in output that must go nowhere")
(out / f"{os.getpid()}.tmp").write_text(json.dumps(report))
(out / f"{os.getpid()}.tmp").rename(out / f"{os.getpid()}.run")
time.sleep(float(sys.argv[2]))
sys.exit(int(sys.argv[3]))
"""


class StandIn:
    def __init__(self, directory: Path) -> None:
        self.script = directory / "stand_in.py"
        self.script.write_text(STAND_IN)
        self.out = directory / "runs"
        self.out.mkdir()

    def command(self, sleep: float = 0.0, status: int = 0) -> str:
        return shlex.join(
            [sys.executable, str(self.script), str(self.out), str(sleep), str(status)]
        )

    def runs(self) -> list[dict]:
        return [json.loads(path.read_text()) for path in self.out.glob("*.run")]

    def settled(self, count: int) -> list[dict]:
        """The runs, once ``count`` have reported and no further one turns up."""
        wait_for(lambda: len(self.runs()) >= count, f"{count} run(s) of the command")
        time.sleep(0.3)
        return self.runs()


def wait_for(predicate, what: str, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.02)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


@pytest.fixture
def stand_in(tmp_path):
    made = StandIn(tmp_path)
    yield made
    for run in made.runs():  # one that was told to linger
        try:
            os.kill(run["pid"], signal.SIGKILL)
        except ProcessLookupError:
            pass


class Recorder:
    """A KeyPhrase with everything it says to the outside kept for inspection."""

    def __init__(self, command: str, clock=time.monotonic, cooldown: float = 30.0) -> None:
        self.errors: list[tuple[str, str]] = []
        self.notices: list[str] = []
        self.logged = io.StringIO()
        log = logging.Logger("keyphrase-test")
        log.addHandler(logging.StreamHandler(self.logged))
        cfg = dict(config.load(), wake_command=command, wake_cooldown_s=cooldown)
        self.wake = keyphrase.KeyPhrase(
            cfg,
            log,
            report_error=lambda key, message: self.errors.append((key, message)),
            notice=self.notices.append,
            clock=clock,
        )


# ------------------------------------------------------------------- running


def test_the_command_runs_and_says_so_without_the_phrase(stand_in):
    seen = Recorder(stand_in.command())
    seen.wake.trigger()
    assert len(stand_in.settled(1)) == 1
    assert seen.notices == ["key phrase heard: ran wake_command"]
    wait_for(lambda: "wake: command exited status=0" in seen.logged.getvalue(), "the reaper")
    assert "wake: detected action=command" in seen.logged.getvalue()
    assert seen.errors == [] and seen.wake.count == 1


def test_a_repeat_within_the_cooldown_does_not_run_it_again(stand_in, clock):
    seen = Recorder(stand_in.command(), clock=clock)
    seen.wake.trigger()
    clock.advance(1.0)
    seen.wake.trigger()
    assert len(stand_in.settled(1)) == 1
    assert "wake: detected action=cooldown" in seen.logged.getvalue()
    assert len(seen.notices) == 1 and seen.wake.count == 2
    clock.advance(30.0)
    seen.wake.trigger()
    assert len(stand_in.settled(2)) == 2


def test_without_a_command_nothing_is_started(monkeypatch):
    def never(*args, **kwargs):
        raise AssertionError("a process was started")

    monkeypatch.setattr(keyphrase.subprocess, "Popen", never)
    seen = Recorder("")
    seen.wake.trigger()
    assert seen.logged.getvalue() == "wake: detected action=none\n"
    assert seen.notices == [] and seen.errors == []


@pytest.mark.parametrize(
    ("command", "kind"),
    [
        ("/nonexistent/wake-program --flag", "FileNotFoundError"),
        ("'an unclosed quote", "ValueError"),
        ("   ", "empty command"),
    ],
)
def test_a_command_that_cannot_start_is_reported_by_type_only(command, kind):
    seen = Recorder(command)
    seen.wake.trigger()
    assert seen.errors == [("wake", f"cannot start the key phrase command ({kind})")]
    assert seen.notices == []
    assert seen.logged.getvalue().endswith("wake: detected action=failed\n")
    assert "action=command" not in seen.logged.getvalue()


def test_each_failed_start_is_logged_even_when_the_report_is_not_repeated(make_listener):
    made = make_listener("/nonexistent/wake-program")
    made.hear("I love you 3000")
    made.hear("I love you 3000")
    assert made.stream.getvalue().count("[ears error]") == 1
    assert made.logged.getvalue().count("wake: detected action=failed") == 2


def test_a_command_ended_by_a_signal_is_logged_and_not_reported(stand_in):
    """A command that keeps running and is stopped later has not failed."""
    seen = Recorder(stand_in.command(sleep=60))
    seen.wake.trigger()
    (run,) = stand_in.settled(1)
    os.kill(run["pid"], signal.SIGTERM)
    wait_for(lambda: "wake: command exited status=-15" in seen.logged.getvalue(), "the reaper")
    time.sleep(0.3)  # the report would come after the log line
    assert seen.errors == []


def test_a_command_that_fails_is_reported_by_its_exit_status(stand_in):
    seen = Recorder(stand_in.command(status=3))
    seen.wake.trigger()
    wait_for(lambda: seen.errors, "the failure report")
    assert seen.errors == [("wake", "the key phrase command failed (exit status 3)")]
    assert "wake: command exited status=3" in seen.logged.getvalue()
    assert "stand-in output" not in seen.logged.getvalue()


# ---------------------------------------------------------- process hygiene


def test_the_command_gets_its_own_session_and_nothing_of_the_listeners(stand_in, tmp_path):
    """The listener's stdout is the event stream, its lock is the microphone,
    and the session-end SIGTERM goes to its process group. The command must
    have none of the three."""
    lock = MicLock()
    assert lock.try_acquire()
    # Left inheritable on purpose: closing it is then the runner's doing.
    os.set_inheritable(lock._fd, True)
    other = os.open(tmp_path / "pipe-stand-in", os.O_WRONLY | os.O_CREAT, 0o600)
    os.set_inheritable(other, True)
    seen = Recorder(stand_in.command(sleep=60))
    try:
        began = time.monotonic()
        seen.wake.trigger()
        assert time.monotonic() - began < 5, "starting the command waited for it"
        (run,) = stand_in.settled(1)
        assert run["sid"] != os.getsid(0)
        assert run["sid"] == run["pid"]
        assert run["fds"] == [0, 1, 2]
        assert run["std_is_null"] == [True, True, True]
        # Let go the way a dying listener does: close, with no unlock. A
        # descriptor shared with the command would keep the microphone taken.
        os.close(lock._fd)
        lock._fd = None
        os.kill(run["pid"], 0)  # still running
        taker = subprocess.run(
            [
                sys.executable,
                "-c",
                "import fcntl, sys\n"
                "handle = open(sys.argv[1], 'r+')\n"
                "fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)\n",
                str(config.lock_path()),
            ],
            timeout=30,
        )
        assert taker.returncode == 0, "the command holds the microphone lock"
    finally:
        os.close(other)
        lock.release()


def test_the_command_does_not_get_the_listeners_environment(stand_in, tmp_path, monkeypatch):
    """The command outlives the session: not the listener's own Python, and
    nothing that names a Claude Code session or configures this listener."""
    venv = tmp_path / "listener-venv"
    others = os.environ["PATH"]
    monkeypatch.setenv("PATH", f"{venv}/bin{os.pathsep}{others}{os.pathsep}{venv}/bin/")
    dropped = (
        "VIRTUAL_ENV",
        "UV",
        "UV_RUN_RECURSION_DEPTH",
        "CLAUDECODE",
        "CLAUDE_PID",
        "CLAUDE_CODE_SESSION_ID",
        "CLAUDE_ANYTHING_ELSE",
        "EARS_MODEL",
        "EARS_WAKE_COMMAND",
        "DONNA_EARS_STARTED",
    )
    for name in dropped:
        monkeypatch.setenv(name, "set-by-the-listener")
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("KEPT_BY_THE_COMMAND", "yes")
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "cache"))  # the user's own setting
    seen = Recorder(stand_in.command())
    seen.wake.trigger()
    (run,) = stand_in.settled(1)
    assert sorted(set(dropped) & set(run["names"])) == []
    assert run["env"]["PATH"] == others
    assert run["env"]["KEPT_BY_THE_COMMAND"] == "yes"
    assert run["env"]["UV_CACHE_DIR"] == str(tmp_path / "cache")
    assert run["env"]["HOME"] == os.environ["HOME"]
    assert run["env"]["DONNA_HOME"] == os.environ["DONNA_HOME"]
    assert os.environ["VIRTUAL_ENV"] == str(venv), "the listener's own is left alone"


def test_without_a_virtual_environment_the_path_is_left_as_it_is():
    environ = {"PATH": "/usr/bin::/bin", "HOME": "/h"}
    assert keyphrase.command_environment(environ) == environ


# ------------------------------------------------------------- in the listener


@pytest.fixture
def make_listener(monkeypatch):
    """A listener whose speech recognition answers with whatever the test says."""

    def make(command: str):
        monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
        monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "wake-session")
        monkeypatch.setenv("EARS_WAKE_COMMAND", command)
        args = types.SimpleNamespace(input_file=None, fast=False, exit_at_eof=False)
        logged = io.StringIO()
        log = logging.Logger("listener-test")
        log.addHandler(logging.StreamHandler(logged))
        stream = io.StringIO()
        made = listen.Listener(config.load(), args, events.EventWriter(stream), log)
        made.stream, made.logged = stream, logged

        def hear(text: str) -> None:
            monkeypatch.setattr(made, "_transcribe", lambda samples: (text, "en"))
            frames = [np.zeros(512, np.float32)] * 50
            made._handle(Segment(frames=frames, started_at=1.0, ended_at=2.6, voiced_seconds=1.6))

        made.hear = hear
        return made

    return make


def test_a_lone_key_phrase_runs_the_command_and_is_kept_nowhere(make_listener, stand_in):
    made = make_listener(stand_in.command())
    made.hear("I love you, 3,000!")
    assert len(stand_in.settled(1)) == 1
    assert len(made.batcher) == 0 and made.utterances == 0
    assert not made.transcript.path.exists()
    assert made.stream.getvalue() == "[ears] key phrase heard: ran wake_command\n"
    wait_for(lambda: "wake: command exited status=0" in made.logged.getvalue(), "the reaper")
    log = made.logged.getvalue().lower()
    assert "wake: detected action=command" in log
    assert "love" not in log and "3000" not in log and "3,000" not in log
    made.write_state("listening")
    assert config.listeners()[0]["wake"] == 1


def test_other_speech_is_delivered_as_before_and_runs_nothing(make_listener, stand_in):
    made = make_listener(stand_in.command())
    made.hear("I love you so much")
    made.hear("tell her I love you 3000")
    assert [u.text for u in made.batcher.take()] == [
        "I love you so much",
        "tell her I love you 3000",
    ]
    assert len(made.transcript.path.read_text().splitlines()) == 2
    time.sleep(0.3)
    assert stand_in.runs() == [] and made.stream.getvalue() == ""


def test_without_a_command_the_phrase_is_still_not_delivered(make_listener):
    made = make_listener("")
    made.hear("I love you 3000.")
    assert len(made.batcher) == 0 and not made.transcript.path.exists()
    assert made.stream.getvalue() == ""
    assert "wake: detected action=none" in made.logged.getvalue()


def test_a_command_that_cannot_start_leaves_the_listener_going(make_listener):
    made = make_listener("/nonexistent/wake-program")
    made.hear("I love you 3000")
    made.hear("and what is the current branch?")
    assert made.stream.getvalue() == (
        "[ears error] cannot start the key phrase command (FileNotFoundError)\n"
    )
    assert "love" not in made.logged.getvalue().lower()
    assert [u.text for u in made.batcher.take()] == ["and what is the current branch?"]
    assert not made.stop.is_set()


def test_a_voice_the_owner_check_drops_runs_nothing(make_listener, stand_in, monkeypatch):
    made = make_listener(stand_in.command())
    dropped = types.SimpleNamespace(
        route=owner.DROP, decision=types.SimpleNamespace(kind="other", reason="not the owner")
    )
    monkeypatch.setattr(made.owner, "assess", lambda segment, samples: dropped)
    made.hear("I love you 3000")
    time.sleep(0.3)
    assert stand_in.runs() == []


def test_an_unverified_reply_still_runs_the_command(make_listener, stand_in, monkeypatch):
    """Anyone can start (issue #3): only a voice the check drops is refused.
    Changing this route should be a decision, not an accident."""
    made = make_listener(stand_in.command())
    unverified = types.SimpleNamespace(route=owner.UNVERIFIED, record=dict)
    monkeypatch.setattr(made.owner, "assess", lambda segment, samples: unverified)
    made.hear("I love you 3000")
    assert len(stand_in.settled(1)) == 1
    assert len(made.batcher) == 0 and not made.transcript.path.exists()
