"""`ears resume` gives the microphone to the session that runs it.

Real listener processes on a recording of silence, with a stand-in speech
server (handover_stand_ins.py); no microphone, no model. "Old" processes behave
as donna 1.1.0 does, which knows nothing about any of this.
"""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import types

import pytest

from donna_ears import cli, config, events, grant, listen
from donna_ears.batcher import Utterance
from donna_ears.segmenter import Segment
from handover_stand_ins import HEARD
from handover_world import World, wait_for


@pytest.fixture
def world(tmp_path):
    made = World(tmp_path)
    try:
        yield made
    finally:
        made.close()


def won_by_pollers(world: World, pollers: list[int]) -> list[int]:
    return [pid for pid, event in world.events() if pid in pollers and event == "won"]


def lock_is_free() -> bool:
    lock = listen.MicLock()
    if not lock.try_acquire():
        return False
    lock.release()
    return True


# ------------------------------------------------------------------ handover


def test_resume_moves_the_microphone_to_the_session_that_runs_it(world):
    a = world.session("session-a").listen()
    a.wait("listening")
    b = world.session("session-b").listen()
    b.queued()
    pollers = world.pollers(3)
    holder, waiter = a, b
    for _ in range(4):
        began = time.monotonic()
        result = waiter.ears("resume")
        assert result.returncode == 0, result.stderr
        assert "this session has the microphone" in result.stdout
        assert time.monotonic() - began < 2.0 + 1.0, "the interpreter's start included"
        assert waiter.status == "listening"
        holder.wait("standby", 5)
        holder.queued()
        assert grant.read() == {}, "a grant is used once"
        holder, waiter = waiter, holder
    assert won_by_pollers(world, pollers) == []
    assert world.most_devices_open_at_once() == 1


def test_the_old_holder_stops_its_speech_server_and_keeps_waiting(world):
    a = world.session("session-a").listen()
    a.wait("listening")
    b = world.session("session-b").listen()
    b.queued()
    b.ears("resume")
    a.queued()
    assert a.events() == ["server-start", "open", "close", "server-stop"]
    assert a.status == "standby" and a.process.poll() is None
    assert a.state()["whisper_pid"] == 0 and "device" not in a.state()


def test_resume_from_a_paused_holder_moves_and_opens_the_microphone(world):
    a = world.session("session-a").listen()
    a.wait("listening")
    b = world.session("session-b").listen()
    b.queued()
    assert a.ears("pause").returncode == 0
    a.wait("paused")
    result = b.ears("resume")
    assert result.returncode == 0 and "this session has the microphone" in result.stdout
    assert config.read_control()["paused"] is False
    a.wait("standby", 5)


def test_resume_does_not_unpause_the_holder_while_the_microphone_moves(monkeypatch, capsys):
    """An old holder would reopen on `paused: false`."""
    config.write_json_atomic(
        config.state_path(os.getppid()),
        {
            "pid": os.getppid(),
            "claude_pid": 999999,
            "session_id": "old",
            "status": "paused",
        },
    )
    config.write_json_atomic(
        config.state_path(os.getpid()),
        {
            "pid": os.getpid(),
            "claude_pid": 4242,
            "session_id": "mine",
            "status": "standby",
            "protocol": grant.PROTOCOL,
        },
    )
    monkeypatch.setenv("CLAUDE_PID", "4242")
    config.write_control(paused=True)
    assert cli.main(["resume"]) == 0
    assert config.read_control()["paused"] is True
    assert grant.read()["pid"] == os.getpid() and grant.read()["session_id"] == "mine"
    assert "older donna" in capsys.readouterr().out


def test_an_old_holder_is_named_and_the_session_is_first_in_line(world):
    old = world.session("old-session-1234").old_holder()
    b = world.session("session-b").listen()
    b.queued()
    pollers = world.pollers(3)
    result = b.ears("resume")
    assert result.returncode == 0, result.stderr
    for needle in (
        "old-sess",
        f"Claude pid {old.claude.pid}",
        "older donna",
        "cannot hand",
        "ears stop",
        "first in line",
    ):
        assert needle in result.stdout
    status = b.ears("status").stdout
    assert "ears: waiting" in status and "first in line: resume requested" in status
    old.stop()
    b.wait("listening")
    assert won_by_pollers(world, pollers) == []
    assert grant.read() == {}


def test_only_the_session_that_asked_gets_the_microphone_when_it_comes_free(world):
    old = world.session("old").old_holder()
    first_in_the_queue = world.session("session-c").listen()
    first_in_the_queue.queued()
    b = world.session("session-b").listen()
    b.queued()
    assert b.ears("resume").returncode == 0
    old.stop()
    b.wait("listening")
    first_in_the_queue.queued()
    assert first_in_the_queue.status == "standby"
    assert first_in_the_queue.events() == [], "it never loaded a model or opened a source"


def test_a_paused_microphone_stays_paused_when_another_session_takes_over(world):
    a = world.session("session-a").listen()
    a.wait("listening")
    b = world.session("session-b").listen()
    b.queued()
    a.ears("pause")
    a.wait("paused")
    a.stop()
    b.wait("paused")
    time.sleep(1.0)
    assert b.status == "paused" and "open" not in b.events()
    assert config.read_control()["paused"] is True
    result = b.ears("resume")
    assert result.returncode == 0 and "listening again" in result.stdout
    b.wait("listening")


def test_a_takeover_still_resets_the_other_switches(world):
    config.write_control(session="gone", paused=False, mode="notes", speak=True, speaker="shadow")
    a = world.session("session-a").listen()
    a.wait("listening")
    control = config.read_control()
    assert (control["mode"], control["speak"], control["speaker"]) == ("live", False, "off")


def test_a_grant_for_a_dead_listener_is_removed_and_blocks_nothing(world):
    gone = subprocess.Popen([sys.executable, "-c", "pass"])
    gone.wait()
    grant.write(gone.pid, "gone")
    a = world.session("session-a").listen()
    a.wait("listening")
    assert grant.read() == {}
    assert "stale" in config.log_path().read_text()
    grant.write(gone.pid, "gone")  # while someone is serving
    wait_for(lambda: grant.read() == {}, 5, "the holder to drop the stale grant")
    assert a.status == "listening"


def test_resume_in_the_holders_own_session_is_as_before(world):
    a = world.session("session-a").listen()
    a.wait("listening")
    a.ears("pause")
    a.wait("paused")
    result = a.ears("resume")
    assert result.returncode == 0 and result.stdout == "ears: listening again.\n"
    a.wait("listening")
    assert grant.read() == {}
    assert a.events("server-start") == ["server-start"]


def test_a_grant_naming_the_holder_resumes_it(world):
    """`ears resume` ran while this listener was still waiting, and it became
    the holder before the grant was written."""
    a = world.session("session-a").listen()
    a.wait("listening")
    a.ears("pause")
    a.wait("paused")
    grant.write(a.process.pid, "session-a")
    a.wait("listening")
    assert grant.read() == {}


def test_pause_withdraws_an_earlier_resume(world):
    old = world.session("old").old_holder()
    b = world.session("session-b").listen()
    b.queued()
    b.ears("resume")
    assert grant.read()
    old.ears("pause")
    assert grant.read() == {}
    assert config.read_control()["paused"] is True
    old.stop()
    b.wait("paused")


def test_a_listener_that_stops_takes_its_grant_with_it(world):
    world.session("old").old_holder()
    b = world.session("session-b").listen()
    b.queued()
    b.ears("resume")
    b.stop()
    assert grant.read() == {}


@pytest.mark.skipif(
    not (shutil.which("say") and shutil.which("ffmpeg")), reason="needs say and ffmpeg"
)
def test_what_was_heard_is_delivered_before_the_microphone_moves(world, tmp_path):
    speech = tmp_path / "speech.aiff"
    subprocess.run(["say", "-o", str(speech), "The deploy is on Friday."], check=True, timeout=60)
    world.settings = {"EARS_PAUSE_S": "600", "EARS_MAX_WAIT_S": "600"}  # held in the batch
    a = world.session("session-a").listen(speech)
    wait_for(lambda: a.state().get("pending"), 30, "an utterance to be waiting in the batch")
    b = world.session("session-b").listen()
    b.queued()
    b.ears("resume")
    a.queued()
    a.stop()
    heard = a.process.stdout.read().splitlines()
    assert len(heard) == 1 and heard[0].startswith("[heard ") and HEARD in heard[0]
    assert HEARD not in config.log_path().read_text()


# ----------------------------------------------------------------- lifetime


@pytest.mark.parametrize("signals", [1, 3])
def test_a_waiting_listener_stops_on_sigterm_and_leaves_no_lock(world, signals):
    mine = listen.MicLock()
    assert mine.try_acquire()
    try:
        b = world.session("session-b").listen()
        b.queued()
        began = time.monotonic()
        for _ in range(signals):
            b.process.send_signal(signal.SIGTERM)
        assert b.process.wait(timeout=15) == 0
        assert time.monotonic() - began < listen.STOP_DEADLINE_S
        assert not config.state_path(b.process.pid).exists()
    finally:
        mine.release()
    assert lock_is_free()


def test_a_waiting_listener_stops_when_its_session_dies(world):
    mine = listen.MicLock()
    assert mine.try_acquire()
    try:
        b = world.session("session-b").listen()
        b.queued()
        b.claude.kill()
        b.claude.wait()
        assert b.process.wait(timeout=15) == 0
    finally:
        mine.release()
    assert lock_is_free()


# ----------------------------------------------------------------- listener


def make_listener(monkeypatch) -> listen.Listener:
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "unit-session")
    args = types.SimpleNamespace(input_file=None, fast=False, exit_at_eof=False)
    stream = io.StringIO()
    log = logging.getLogger("handover-test")
    log.addHandler(logging.NullHandler())
    made = listen.Listener(config.load(), args, events.EventWriter(stream), log)
    made.stream = stream
    return made


def another_waiter() -> int:
    """A grant for a listener that is alive and is not this one."""
    pid = os.getppid()
    config.write_json_atomic(
        config.state_path(pid),
        {"pid": pid, "session_id": "other", "status": "standby", "protocol": grant.PROTOCOL},
    )
    grant.write(pid, "other")
    return pid


def test_a_waiter_lets_go_of_a_microphone_that_is_for_someone_else(monkeypatch):
    listener = make_listener(monkeypatch)
    another_waiter()
    result = []
    waiting = threading.Thread(
        target=lambda: result.append(listener._wait_for_microphone()), daemon=True
    )
    waiting.start()
    try:
        time.sleep(0.5)
        assert waiting.is_alive(), "it must not serve"
        grant.cancel()
        waiting.join(3.0)
        assert result == [False]
    finally:
        listener.stop.set()
        waiting.join(3.0)
        listener._lock.release()


@pytest.mark.parametrize(
    "state",
    [
        {"status": "standby"},  # an old listener cannot use a grant
        {"status": "standby", "protocol": 2, "detail": "unattended session"},
        {"status": "standby", "protocol": 2, "session_id": "somebody else"},
    ],
)
def test_a_grant_nobody_can_use_is_stale(state):
    pid = os.getppid()
    config.write_json_atomic(config.state_path(pid), {"pid": pid, "session_id": "other", **state})
    grant.write(pid, "other")
    assert grant.live() is None and grant.read() == {}


class Server:
    pid = 0

    def __init__(self) -> None:
        self.stopped = False

    def stop(self) -> None:
        self.stopped = True

    def transcribe(self, samples):
        return "said too late", "en"


def a_segment() -> Segment:
    import numpy as np

    frames = [np.zeros(512, np.float32)] * 40
    return Segment(frames=frames, started_at=1.0, ended_at=2.3, voiced_seconds=1.3)


def test_handing_over_waits_for_the_transcription_in_flight(monkeypatch):
    listener = make_listener(monkeypatch)
    server = listener.server = Server()
    listener._stt_queue.put(a_segment())

    def finish_later():
        segment = listener._stt_queue.get()
        time.sleep(0.5)
        listener._handle(segment)
        listener._stt_queue.task_done()

    threading.Thread(target=finish_later, daemon=True).start()
    listener._retire()
    assert "said too late" in listener.stream.getvalue()
    assert server.stopped and listener.server is None


def test_a_transcription_that_does_not_finish_in_time_is_dropped(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_DRAIN_S", 0.2)
    server = listener.server = Server()
    release, finished = threading.Event(), threading.Event()

    def slow(samples):
        release.wait(10)
        return "said too late", "en"

    server.transcribe = slow
    queue = listener._stt_queue
    threading.Thread(target=listener._stt_worker, args=(None, queue), daemon=True).start()
    queue.put(a_segment())
    listener.batcher.add(Utterance(text="heard in time", started_at=1.0, ended_at=2.0))
    began = time.monotonic()
    listener._retire()
    assert time.monotonic() - began < 3.0
    release.set()
    threading.Thread(target=lambda: (queue.join(), finished.set()), daemon=True).start()
    assert finished.wait(5.0)
    assert "heard in time" in listener.stream.getvalue()
    assert "said too late" not in listener.stream.getvalue()
    assert len(listener.batcher) == 0 and server.stopped


# ---------------------------------------------------------------------- cli


def listener_state(pid: int, **fields) -> None:
    state = {
        "pid": pid,
        "claude_pid": 4242,
        "session_id": "mine",
        "status": "standby",
        "protocol": grant.PROTOCOL,
    }
    state.update(fields)
    config.write_json_atomic(config.state_path(pid), state)


@pytest.fixture
def in_session(monkeypatch):
    monkeypatch.setenv("CLAUDE_PID", "4242")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mine")


def test_resume_without_a_listener_of_its_own_changes_nothing(capsys, in_session):
    listener_state(os.getpid(), claude_pid=999999, session_id="theirs", status="paused")
    config.write_control(paused=True)
    assert cli.main(["resume"]) == 1
    assert "no listener is running for this session" in capsys.readouterr().out
    assert config.read_control()["paused"] is True and grant.read() == {}


def test_an_old_listener_of_its_own_cannot_take_the_microphone(capsys, in_session):
    listener_state(os.getpid(), protocol=None)
    assert cli.main(["resume"]) == 1
    out = capsys.readouterr().out
    assert "older donna" in out and "restart this session" in out
    assert grant.read() == {}


def test_an_unattended_session_cannot_take_the_microphone(capsys, in_session):
    listener_state(os.getpid(), detail="unattended session")
    assert cli.main(["resume"]) == 1
    assert "unattended" in capsys.readouterr().out
    assert grant.read() == {}


def test_resume_says_when_the_microphone_has_not_arrived(capsys, monkeypatch, in_session):
    monkeypatch.setattr(cli, "HANDOVER_WAIT_S", 0.2)
    listener_state(os.getpid())
    assert cli.main(["resume"]) == 0
    assert "first in line" in capsys.readouterr().out
    assert grant.read()["pid"] == os.getpid()


def context(capsys, monkeypatch) -> dict:
    monkeypatch.setenv("CLAUDE_CODE_ENTRYPOINT", "cli")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ATTENDED", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"source": "startup"})))
    assert cli.main(["context"]) == 0
    return json.loads(capsys.readouterr().out)


def test_a_session_in_standby_is_told_how_to_take_the_microphone(capsys, monkeypatch, in_session):
    listener_state(os.getpid(), claude_pid=999999, session_id="theirs", status="listening")
    out = context(capsys, monkeypatch)
    assert (
        "`ears resume` in this session takes the microphone"
        in (out["hookSpecificOutput"]["additionalContext"])
    )


def test_a_session_is_not_told_a_paused_microphone_is_live(capsys, monkeypatch, in_session):
    config.write_control(paused=True)
    out = context(capsys, monkeypatch)
    assert "paused" in out["systemMessage"] and "live" not in out["systemMessage"]
    assert "ears resume" in out["hookSpecificOutput"]["additionalContext"]


def test_a_resume_during_the_handover_keeps_the_microphone_here(monkeypatch):
    """The latest `ears resume` wins, and the lock is never let go for it."""
    listener = make_listener(monkeypatch)
    assert listener._lock.try_acquire()
    try:
        listener.write_state("standby")
        grant.write(os.getpid(), "unit-session")
        assert listener._let_go() is True
        assert not lock_is_free() and grant.read() == {}
    finally:
        listener._lock.release()


def test_a_waiter_logs_once_that_the_microphone_is_for_someone_else(monkeypatch):
    listener = make_listener(monkeypatch)
    said = []
    monkeypatch.setattr(listener.log, "info", lambda message, *args: said.append(message % args))
    another_waiter()
    waiting = threading.Thread(target=listener._wait_for_microphone, daemon=True)
    waiting.start()
    time.sleep(0.6)  # several turns of finding the lock free
    listener.stop.set()
    waiting.join(3.0)
    assert [m for m in said if "for another session" in m] == [
        "standby: the microphone is for another session"
    ]


def test_an_ex_holder_queues_at_once_when_resume_then_runs_in_its_session(monkeypatch):
    """The microphone is coming back: the new holder lets go only once this
    listener is blocked on the lock, so it must not sit out its settle time."""
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_SETTLE_S", 30.0)
    assert listener._lock.try_acquire()
    other = another_waiter()
    config.write_json_atomic(
        config.state_path(other),
        {
            "pid": other,
            "session_id": "other",
            "status": "standby",
            "protocol": grant.PROTOCOL,
            "queued": True,
        },
    )
    result = []
    leaving = threading.Thread(target=lambda: result.append(listener._let_go()), daemon=True)
    leaving.start()
    try:
        wait_for(lock_is_free, 5, "the lock to be released")
        listener.write_state("standby")
        grant.write(os.getpid(), "unit-session")
        leaving.join(3.0)
        assert result == [False]
    finally:
        listener.stop.set()
        leaving.join(3.0)


def test_a_stop_during_a_handover_does_not_serve_again(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listener, "_relay_signals", lambda fd: None)
    monkeypatch.setattr(listener, "_watchdog", lambda: None)  # it would end pytest
    monkeypatch.setattr(listen.signal, "signal", lambda *a: None)
    monkeypatch.setattr(listen.signal, "set_wakeup_fd", lambda *a, **k: None)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)
    served = []

    def serve(granted):
        served.append(granted)
        assert len(served) < 3, "served again and again after being asked to stop"
        listener.stop.set()
        return None  # handed over, as the session ends

    monkeypatch.setattr(listener, "_serve", serve)
    monkeypatch.setattr(listener, "_let_go", lambda: True)
    assert listener.run() == 0
    assert served == [False]
