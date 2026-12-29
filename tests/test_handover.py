"""`ears resume` gives the microphone to the session that runs it.

Real listener processes on a recording of silence, with a stand-in speech
server (handover_stand_ins.py); no microphone, no model. "Old" processes behave
as donna 1.1.0 does, which knows nothing about any of this.
"""

from __future__ import annotations

import contextlib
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
from pathlib import Path

import numpy as np
import pytest

from donna_ears import audio, cli, config, events, grant, listen, stt, voice
from donna_ears.batcher import Utterance
from donna_ears.segmenter import Segment
from handover_stand_ins import HEARD
from handover_world import EARS, World, wait_for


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
        {
            "pid": pid,
            "session_id": "other",
            "status": "standby",
            "protocol": grant.PROTOCOL,
            "process_start": config.process_start(pid),
        },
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
        assert let_go_within(listener) is True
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
            "process_start": config.process_start(other),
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
        assert result == [None]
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


# --------------------------------------------------- a handover called off
# The holder has closed its device and the listener it should let go to is not
# waiting yet: here a process that never will.


def a_target_that_never_queues(world: World) -> subprocess.Popen:
    target = world.spawn([sys.executable, "-c", "import time; time.sleep(900)"])
    config.write_json_atomic(
        config.state_path(target.pid),
        {
            "pid": target.pid,
            "session_id": "target",
            "status": "standby",
            "protocol": 2,
            "process_start": config.process_start(target.pid),
        },
    )
    return target


def a_holder_in_mid_handover(world: World):
    a = world.session("session-a").listen()
    a.wait("listening")
    c = world.session("session-c").listen()
    c.queued()
    pollers = world.pollers(3)
    target = a_target_that_never_queues(world)
    grant.write(target.pid, "target")
    wait_for(lambda: a.events("server-stop"), 10, "the holder to have closed everything")
    return a, c, pollers, target


def test_a_target_that_dies_during_the_handover_leaves_the_microphone_where_it_was(world):
    a, c, pollers, target = a_holder_in_mid_handover(world)
    target.kill()
    target.wait()
    wait_for(lambda: a.status == "listening", 10, "the holder to listen again")
    assert not lock_is_free()
    assert c.status == "standby" and c.events() == []
    assert won_by_pollers(world, pollers) == []
    assert grant.read() == {}
    assert "called off" in config.log_path().read_text()


def test_a_pause_during_the_handover_leaves_the_holder_paused(world):
    a, c, pollers, _target = a_holder_in_mid_handover(world)
    assert c.ears("pause").returncode == 0
    wait_for(lambda: a.status == "paused", 10, "the holder to be paused")
    time.sleep(1.0)
    assert a.status == "paused" and not lock_is_free()
    assert a.events("open") == ["open"], "nothing reopened"
    assert c.status == "standby" and c.events() == []
    assert won_by_pollers(world, pollers) == []
    assert config.read_control()["paused"] is True


def a_waiter_that_is(queued: bool) -> int:
    pid = another_waiter()
    config.write_json_atomic(
        config.state_path(pid),
        {
            "pid": pid,
            "session_id": "other",
            "status": "standby",
            "protocol": grant.PROTOCOL,
            "process_start": config.process_start(pid),
            "queued": queued,
        },
    )
    return pid


def letting_go(listener) -> tuple[threading.Thread, list]:
    result: list = []
    thread = threading.Thread(target=lambda: result.append(listener._let_go()), daemon=True)
    thread.start()
    return thread, result


def let_go_within(listener, seconds: float = 10.0) -> bool | None:
    """What ``_let_go()`` answers. One that never does fails the test instead
    of hanging it; ``seconds`` is far above the waits the tests set."""
    thread, result = letting_go(listener)
    thread.join(seconds)
    if thread.is_alive():
        listener.stop.set()  # ends its loop
        thread.join(3.0)
        pytest.fail(f"_let_go() had not answered after {seconds:g} s")
    assert result, "_let_go() raised"
    return result[0]


def test_the_lock_is_not_let_go_before_the_target_is_waiting_for_it(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_SETTLE_S", 0.1)
    assert listener._lock.try_acquire()
    a_waiter_that_is(queued=False)
    leaving, result = letting_go(listener)
    try:
        time.sleep(0.8)
        assert leaving.is_alive() and not lock_is_free()
        a_waiter_that_is(queued=True)
        leaving.join(3.0)
        assert result == [None] and lock_is_free()
    finally:
        listener.stop.set()
        leaving.join(3.0)
        listener._lock.release()


def test_a_grant_withdrawn_just_before_the_release_keeps_the_lock(monkeypatch):
    listener = make_listener(monkeypatch)
    assert listener._lock.try_acquire()
    try:
        a_waiter_that_is(queued=True)
        grant.cancel()
        assert let_go_within(listener) is False
        assert not lock_is_free()
    finally:
        listener._lock.release()


def test_a_stop_while_waiting_for_the_target_ends_the_wait(monkeypatch):
    listener = make_listener(monkeypatch)
    assert listener._lock.try_acquire()
    a_waiter_that_is(queued=False)
    leaving, result = letting_go(listener)
    try:
        listener.stop.set()
        leaving.join(3.0)
        assert result == [None]
    finally:
        listener._lock.release()


def test_pause_works_while_no_listener_is_the_holder_for_a_moment(capsys, in_session):
    """A holder in mid-handover, its grant already gone: `ears pause` must
    still mute what it is about to go back to."""
    listener_state(os.getpid(), detail="handing the microphone over")
    assert cli.main(["pause"]) == 0
    assert config.read_control()["paused"] is True


def test_pause_is_still_refused_where_nothing_could_listen(capsys, in_session):
    listener_state(os.getpid(), detail="unattended session")
    assert cli.main(["pause"]) == 1
    assert config.read_control()["paused"] is False


# --------------------------------------------------------- a later command


def test_the_earlier_of_two_resumes_is_told_the_later_one_got_it(world):
    a = world.session("session-a").listen()
    a.wait("listening")
    b = world.session("session-b").listen()
    b.queued()
    c = world.session("session-c").listen()
    c.queued()
    a.process.send_signal(signal.SIGSTOP)  # hold the handover until both have asked
    try:
        first = world.spawn(
            [sys.executable, EARS, "resume"], env=b.env, stdout=subprocess.PIPE, text=True
        )
        wait_for(lambda: grant.read().get("session_id") == "session-b", 10, "the first resume")
        second = world.spawn(
            [sys.executable, EARS, "resume"], env=c.env, stdout=subprocess.PIPE, text=True
        )
        wait_for(lambda: grant.read().get("session_id") == "session-c", 10, "the second resume")
    finally:
        a.process.send_signal(signal.SIGCONT)
    said_first, said_second = first.communicate(timeout=20)[0], second.communicate(timeout=20)[0]
    assert "this session has the microphone" in said_second
    assert "after this one" in said_first and "first in line" not in said_first


def resume_overtaken(monkeypatch, capsys, then) -> str:
    """`ears resume` here, and ``then`` happens while it waits for the outcome."""
    monkeypatch.setattr(cli, "HANDOVER_WAIT_S", 0.6)
    listener_state(os.getpid())

    def overtake():
        wait_for(lambda: grant.read().get("pid") == os.getpid(), 5, "the grant")
        then()

    later = threading.Thread(target=overtake, daemon=True)
    later.start()
    assert cli.main(["resume"]) == 0
    later.join(3.0)
    return capsys.readouterr().out


def test_a_resume_taken_over_and_already_used_is_not_first_in_line(capsys, monkeypatch, in_session):
    out = resume_overtaken(monkeypatch, capsys, grant.cancel)  # as once the other took it
    assert "after this one" in out and "first in line" not in out


def test_a_resume_that_a_pause_withdrew_says_so(capsys, monkeypatch, in_session):
    out = resume_overtaken(monkeypatch, capsys, grant.pause)
    assert "`ears pause` ran after" in out and "first in line" not in out


# ------------------------------------------------------------ what the model is told


def test_the_model_is_told_never_to_take_the_microphone_unasked(capsys, monkeypatch, in_session):
    listener_state(os.getpid(), claude_pid=999999, session_id="theirs", status="listening")
    told = context(capsys, monkeypatch)["hookSpecificOutput"]["additionalContext"]
    standby = cli.STANDBY_NOTE
    assert standby in told
    assert "Run it only when the user asks" in standby
    protocol = cli.protocol()
    assert "`ears resume` gives the microphone to this session" in protocol
    assert "never run it unasked" in protocol


def test_a_resume_whose_listener_stops_says_so(capsys, monkeypatch, in_session):
    def stop():
        grant.cancel()
        config.state_path(os.getpid()).unlink()

    config.write_control(paused=True)
    out = resume_overtaken(monkeypatch, capsys, stop)
    assert "listener stopped" in out and "pause" not in out


def test_a_resume_that_arrived_but_is_not_listening_yet_says_so(capsys, monkeypatch, in_session):
    def take_it():
        listener_state(os.getpid(), status="starting")
        assert grant.take(os.getpid(), "mine", leaving=lambda: False) == "mine"

    out = resume_overtaken(monkeypatch, capsys, take_it)
    assert "has the microphone" in out and "not listening yet" in out


# ------------------------------------------------ one lock for the switches
# Every writer of control.json reads the whole file and replaces it.


def a_pause_lands_inside_the_next_control_write(monkeypatch) -> list[threading.Thread]:
    """`ears pause`, between the next writer's read of control.json and its
    replacing of the file."""
    real = config.write_json_atomic
    pausing: list[threading.Thread] = []

    def write(path, data):
        if path == config.control_path() and not pausing:
            pausing.append(threading.Thread(target=grant.pause, daemon=True))
            pausing[0].start()
            pausing[0].join(0.5)  # a writer that holds the lock makes it wait
        real(path, data)

    monkeypatch.setattr(config, "write_json_atomic", write)
    return pausing


def test_a_pause_during_the_session_start_write_is_kept(monkeypatch):
    listener = make_listener(monkeypatch)
    listener.args.input_file = "unused.wav"  # so no indicator is built
    monkeypatch.setattr(listen.stt, "model_path", lambda cfg: Path("/nonexistent"))
    monkeypatch.setattr(listen.stt, "model_is_named", lambda cfg: False)
    pausing = a_pause_lands_inside_the_next_control_write(monkeypatch)
    assert listener._serve() == listen.EXIT_FATAL  # stops right after the switches
    pausing[0].join(5.0)
    assert config.read_control()["paused"] is True
    assert config.read_json(config.control_path())["session"] == "unit-session"


@pytest.mark.parametrize(
    "argv, key, value",
    [
        (["mode", "notes"], "mode", "notes"),
        (["speaker", "shadow"], "speaker", "shadow"),
        (["voice", "on"], "speak", True),
        (["voice", "off"], "speak", False),
    ],
)
def test_a_pause_during_another_commands_write_is_kept(monkeypatch, argv, key, value):
    monkeypatch.setattr(voice, "warm", lambda: None)
    monkeypatch.setattr(voice, "hush", lambda: False)
    pausing = a_pause_lands_inside_the_next_control_write(monkeypatch)
    assert cli.main(argv) == 0
    pausing[0].join(5.0)
    control = config.read_control()
    assert control["paused"] is True and control[key] == value


# ------------------------------------------------- the holder's own grant


class QuietSource:
    name = "stand-in"
    follows_default = False
    is_microphone = False
    opens = 0

    def open(self) -> None:
        self.opens += 1

    def close(self) -> None:
        pass

    def read(self, timeout):
        time.sleep(0.02)
        return None


def right_after_the_grant_is_looked_at(monkeypatch, then) -> None:
    """Run ``then`` the moment ``grant.lock`` is first let go of."""
    real = grant._locked
    done: list[bool] = []

    @contextlib.contextmanager
    def locked():
        with real():
            yield
        if not done:
            done.append(True)
            then()

    monkeypatch.setattr(grant, "_locked", locked)


def a_paused_holder_with_its_own_grant(monkeypatch, then):
    listener = make_listener(monkeypatch)
    listener.vad = types.SimpleNamespace(reset_states=lambda: None)
    listener.write_state("paused")
    config.write_control(paused=True)
    grant.write(os.getpid(), "unit-session")
    right_after_the_grant_is_looked_at(monkeypatch, then)
    source = QuietSource()
    thread = threading.Thread(target=listener._capture, args=(source,), daemon=True)
    thread.start()
    return listener, source, thread


def test_a_pause_right_after_the_holder_saw_its_own_grant_wins(monkeypatch):
    listener, source, thread = a_paused_holder_with_its_own_grant(monkeypatch, grant.pause)
    try:
        time.sleep(1.0)
        assert config.read_control()["paused"] is True
        assert source.opens == 0
    finally:
        listener.stop.set()
        thread.join(3.0)


def test_a_resume_elsewhere_right_after_the_holder_saw_its_own_grant_wins(monkeypatch):
    listener, _source, thread = a_paused_holder_with_its_own_grant(monkeypatch, another_waiter)
    try:
        thread.join(3.0)
        assert not thread.is_alive() and listener._handing_over
        assert grant.read()["session_id"] == "other", "the newer grant is not removed"
    finally:
        listener.stop.set()
        thread.join(3.0)


# -------------------------------------------------- a grant gone stale


def test_a_grant_whose_pid_now_belongs_to_another_process_is_stale(world):
    stranger = world.spawn([sys.executable, "-c", "import time; time.sleep(900)"])
    config.write_json_atomic(
        config.state_path(stranger.pid),
        {
            "pid": stranger.pid,
            "session_id": "target",
            "status": "standby",
            "protocol": grant.PROTOCOL,
            "queued": True,
            "process_start": "Thu Jan  1 00:00:00 1970",  # the listener that died
        },
    )
    grant.write(stranger.pid, "target")
    assert grant.live() is None and grant.read() == {}


def test_a_listeners_start_reads_the_same_from_any_environment(monkeypatch):
    listener = make_listener(monkeypatch)
    listener.write_state("standby")
    recorded = config.read_json(config.state_path(os.getpid()))["process_start"]
    grant.write(os.getpid(), "unit-session")
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    monkeypatch.setenv("LC_ALL", "pt_PT.UTF-8")
    assert recorded and config.process_start(os.getpid()) == recorded
    assert grant.live() is not None


def logged(monkeypatch, listener) -> list[str]:
    said: list[str] = []
    monkeypatch.setattr(listener.log, "info", lambda message, *args: said.append(message % args))
    monkeypatch.setattr(listener.log, "warning", lambda message, *args: said.append(message % args))
    return said


def test_the_wait_for_a_target_that_never_queues_has_an_end(monkeypatch):
    listener = make_listener(monkeypatch)
    said = logged(monkeypatch, listener)
    monkeypatch.setattr(listen, "HANDOVER_TARGET_S", 0.4, raising=False)
    assert listener._lock.try_acquire()
    config.write_control(paused=True)
    a_waiter_that_is(queued=False)
    leaving, result = letting_go(listener)
    try:
        leaving.join(4.0)
        assert result == [False]
        assert not lock_is_free() and grant.read() == {}
        assert config.read_control()["paused"] is True
        assert len([m for m in said if "waiting for" in m]) == 1
        assert len([m for m in said if "did not queue" in m]) == 1
    finally:
        listener.stop.set()
        leaving.join(3.0)
        listener._lock.release()


def test_a_newer_resume_gets_the_whole_wait(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_TARGET_S", 2.0, raising=False)
    assert listener._lock.try_acquire()
    other = a_waiter_that_is(queued=False)
    leaving, result = letting_go(listener)
    try:
        time.sleep(1.2)
        grant.write(other, "other")  # asked again
        time.sleep(1.2)
        assert leaving.is_alive() and grant.read(), "the first one's time is not its time"
        leaving.join(4.0)
        assert result == [False]
    finally:
        listener.stop.set()
        leaving.join(3.0)
        listener._lock.release()


def test_a_holder_listens_again_when_the_target_never_queues(world):
    a, c, pollers, _target = a_holder_in_mid_handover(world)
    wait_for(lambda: a.status == "listening", 25, "the holder to give up and listen again")
    assert not lock_is_free() and grant.read() == {}
    assert c.status == "standby" and c.events() == []
    assert won_by_pollers(world, pollers) == []


# ------------------------------------------------- one speech server at most


class Gated:
    """A speech server that fails once and then restarts slowly."""

    pid = 0

    def __init__(self, gate_in: str) -> None:
        self.gate_in = gate_in  # "stop" or "start"
        self.reached, self.opened = threading.Event(), threading.Event()
        self.starting = False
        self.started = 0

    def transcribe(self, samples):
        raise stt.SttError("not answering")

    def _gate(self, where: str) -> None:
        if where == self.gate_in and not self.reached.is_set():
            self.reached.set()
            assert self.opened.wait(10)

    def stop(self) -> None:
        self._gate("stop")

    def start(self) -> None:
        self.started += 1
        self.starting = True
        try:
            self._gate("start")
        finally:
            self.starting = False

    def kill(self) -> None:
        if self.starting:
            self.opened.set()  # as the real start() ends when its process dies


def a_worker_restarting(monkeypatch, gate_in: str):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_DRAIN_S", 0.2)
    server = listener.server = Gated(gate_in)
    worker = threading.Thread(target=listener._transcribe, args=(None,), daemon=True)
    worker.start()
    assert server.reached.wait(5.0)
    retiring = threading.Thread(target=listener._retire, daemon=True)
    retiring.start()
    time.sleep(0.8)  # past the drain
    return listener, server, worker, retiring


def test_a_retiring_holder_does_not_restart_its_speech_server(monkeypatch):
    listener, server, worker, retiring = a_worker_restarting(monkeypatch, "stop")
    server.opened.set()
    worker.join(5.0)
    retiring.join(5.0)
    assert not worker.is_alive() and not retiring.is_alive()
    assert server.started == 0
    assert listener.stream.getvalue() == ""


def test_retiring_ends_a_restart_already_under_way(monkeypatch):
    listener, server, worker, retiring = a_worker_restarting(monkeypatch, "start")
    try:
        retiring.join(3.0)
        assert not retiring.is_alive() and not server.starting
        worker.join(3.0)
        assert listener.stream.getvalue() == "", "not a failure to tell the model about"
    finally:
        server.opened.set()


# ------------------------------------------------ what a new session is told


@pytest.mark.parametrize("status", ["paused", "starting", "listening"])
def test_a_session_waiting_on_a_paused_microphone_is_told_both(
    capsys, monkeypatch, in_session, status
):
    listener_state(os.getpid(), claude_pid=999999, session_id="theirs", status=status)
    config.write_control(paused=True)
    out = context(capsys, monkeypatch)
    told = out["hookSpecificOutput"]["additionalContext"]
    for needle in (
        "waiting list",
        "stays closed until `ears resume` is run",
        "Run it only when the user asks",
    ):
        assert needle in told
    shown = out["systemMessage"]
    assert "standby" in shown and "paused" in shown and "ears resume" in shown


@pytest.mark.parametrize("status", ["listening", "paused", "starting", "error"])
def test_a_session_is_in_standby_whatever_the_holder_is_doing(
    capsys, monkeypatch, in_session, status
):
    listener_state(os.getpid(), claude_pid=999999, session_id="theirs", status=status)
    out = context(capsys, monkeypatch)
    assert "standby" in out["systemMessage"]
    assert cli.STANDBY_NOTE in out["hookSpecificOutput"]["additionalContext"]


# ------------------------------------------------------- an ending session


def test_a_stop_while_retiring_does_not_use_up_the_sessions_own_grant(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listener, "_relay_signals", lambda fd: None)
    monkeypatch.setattr(listener, "_watchdog", lambda: None)  # it would end pytest
    monkeypatch.setattr(listen.signal, "signal", lambda *a: None)
    monkeypatch.setattr(listen.signal, "set_wakeup_fd", lambda *a, **k: None)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ATTENDED", raising=False)

    class Ending(Server):
        def stop(self) -> None:  # the session ends while the server is stopping
            super().stop()
            config.write_control(paused=True)
            grant.write(os.getpid(), "unit-session")
            listener.stop.set()

    def serve(granted):
        listener.write_state("standby", detail="handing the microphone over")
        listener.server = Ending()
        listener._retire()
        return None

    monkeypatch.setattr(listener, "_serve", serve)
    assert listener.run() == 0
    assert config.read_control()["paused"] is True
    assert grant.read() == {}


def test_an_ending_holder_still_lets_go_to_a_waiting_target(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_SETTLE_S", 0.1)
    assert listener._lock.try_acquire()
    try:
        a_waiter_that_is(queued=True)
        listener.stop.set()
        assert let_go_within(listener) is None
        assert lock_is_free()
    finally:
        listener._lock.release()


# ------------------------------------------- a process that cannot be checked


def stand_in_ps(monkeypatch, tmp_path: Path, body: str) -> None:
    """Replace ``ps``, for the process start lookup, with a shell script."""
    bin_dir = tmp_path / "stand-in-bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "ps"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)
    monkeypatch.setattr(config, "PS", str(script), raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(grant, "_reported", False, raising=False)


BROKEN_PS = {"fails": "exit 1", "times out": "exec sleep 30"}


def a_stale_queued_target(world: World) -> int:
    """What a killed listener leaves, its pid now an unrelated process's."""
    stranger = world.spawn([sys.executable, "-c", "import time; time.sleep(900)"])
    config.write_json_atomic(
        config.state_path(stranger.pid),
        {
            "pid": stranger.pid,
            "session_id": "target",
            "status": "standby",
            "protocol": grant.PROTOCOL,
            "queued": True,
            "process_start": "Thu Jan  1 00:00:00 1970",
        },
    )
    grant.write(stranger.pid, "target")
    return stranger.pid


@pytest.mark.parametrize("body", BROKEN_PS.values(), ids=BROKEN_PS)
def test_the_lock_is_never_let_go_to_a_process_that_cannot_be_checked(
    world, monkeypatch, tmp_path, body
):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_TARGET_S", 0.5)
    monkeypatch.setattr(listen, "HANDOVER_SETTLE_S", 0.1)
    assert listener._lock.try_acquire()
    stand_in_ps(monkeypatch, tmp_path, body)
    a_stale_queued_target(world)
    leaving, result = letting_go(listener)
    try:
        leaving.join(15.0)
        assert result == [False]
        assert not lock_is_free() and grant.read() == {}
    finally:
        listener.stop.set()
        leaving.join(3.0)
        listener._lock.release()


def test_a_failed_lookup_is_logged_once_and_tried_again(monkeypatch, tmp_path):
    listener = make_listener(monkeypatch)
    pid = another_waiter()
    config.write_json_atomic(
        config.state_path(pid),
        {**config.read_json(config.state_path(pid)), "process_start": config.process_start(pid)},
    )
    said = logged(monkeypatch, listener)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 0.0, raising=False)
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    for _ in range(3):
        assert grant.live(listener.log) is None
    assert len([m for m in said if "cannot read when" in m]) == 1
    stand_in_ps(monkeypatch, tmp_path, 'exec /bin/ps "$@"')
    assert grant.live(listener.log)["pid"] == pid, "the grant was kept for when it can be checked"


def test_a_lookup_that_just_failed_is_not_repeated_at_once(world, monkeypatch, tmp_path):
    asked = tmp_path / "asked"
    stand_in_ps(monkeypatch, tmp_path, f"echo >> '{asked}'; exit 1")
    a_stale_queued_target(world)
    for _ in range(20):
        assert grant.live() is None
    assert len(asked.read_text().splitlines()) == 1


def test_the_lookup_does_not_depend_on_path(world, monkeypatch, tmp_path):
    a_stale_queued_target(world)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert grant.live() is None and grant.read() == {}


def test_a_listener_that_cannot_read_its_own_start_says_so(monkeypatch, tmp_path, caplog):
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    with caplog.at_level(logging.WARNING, logger="handover-test"):
        make_listener(monkeypatch)
    assert [r for r in caplog.records if "own start time" in r.getMessage()]


# ------------------------------------------------- no lookup inside the lock


def test_a_stalled_lookup_does_not_delay_pause(world, monkeypatch, tmp_path):
    asked = tmp_path / "asked"
    stand_in_ps(monkeypatch, tmp_path, f"echo >> '{asked}'; exec sleep 30")
    a_stale_queued_target(world)
    looking = threading.Thread(target=grant.live, daemon=True)
    looking.start()
    wait_for(asked.exists, 5, "the lookup to start")
    began = time.monotonic()
    grant.pause()
    assert time.monotonic() - began < 0.3
    looking.join(8.0)
    assert not looking.is_alive()
    assert config.read_control()["paused"] is True and grant.read() == {}


def watched_lookups(monkeypatch, during=None) -> list[bool]:
    """For each lookup: was ``grant.lock`` free while it ran?"""
    real = config.process_start
    free: list[bool] = []

    def lookup(pid):
        probe = listen.FileLock(config.grant_lock_path())
        free.append(probe.try_acquire())
        probe.release()
        if during and len(free) == 1:
            during()
        return real(pid)

    monkeypatch.setattr(config, "process_start", lookup)
    return free


def test_the_lock_is_never_held_across_a_lookup(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_SETTLE_S", 0.2)
    assert listener._lock.try_acquire()
    try:
        a_waiter_that_is(queued=True)
        monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 0.0)  # look every time
        free = watched_lookups(monkeypatch)
        assert grant.live() is not None
        assert free == [True]
        verdict = grant.take(os.getpid(), "unit-session", leaving=lambda: False)
        assert verdict == "other"
        assert let_go_within(listener) is None
        assert len(free) >= 3 and all(free)
    finally:
        listener._lock.release()


def test_a_pause_during_a_lookup_is_seen_afterwards(monkeypatch):
    make_listener(monkeypatch)
    a_waiter_that_is(queued=True)
    pausing = threading.Thread(target=grant.pause, daemon=True)

    def pause() -> None:
        pausing.start()
        pausing.join(0.5)

    watched_lookups(monkeypatch, during=pause)
    assert grant.live() is None
    pausing.join(5.0)
    assert config.read_control()["paused"] is True


def test_the_handover_loops_look_the_target_up_only_to_let_go(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_SETTLE_S", 0.5)
    assert listener._lock.try_acquire()
    a_waiter_that_is(queued=False)
    ready = {**config.read_json(config.state_path(os.getppid())), "queued": True}
    free = watched_lookups(monkeypatch)
    leaving, result = letting_go(listener)
    try:
        time.sleep(0.5)
        assert free == [], "nothing to check until it queues"
        config.write_json_atomic(config.state_path(os.getppid()), ready)
        leaving.join(5.0)
        assert result == [None] and len(free) == 1
    finally:
        listener.stop.set()
        leaving.join(3.0)
        listener._lock.release()


# ------------------------------------ a signal while the grant is being taken


def stopped_inside_take(monkeypatch, listener, run) -> list:
    """Call ``run`` on a thread; SIGTERM arrives while its ``take`` waits for
    ``grant.lock``."""
    entered = threading.Event()
    real = grant.take

    def take(*args, **kwargs):
        entered.set()
        return real(*args, **kwargs)

    monkeypatch.setattr(grant, "take", take)
    listener.write_state("paused")  # without a state, the grant would be stale
    config.write_control(paused=True)
    grant.write(os.getpid(), "unit-session")
    held = listen.FileLock(config.grant_lock_path())
    held.acquire()
    result: list = []
    thread = threading.Thread(target=lambda: result.append(run()), daemon=True)
    try:
        thread.start()
        assert entered.wait(5.0)
        time.sleep(0.3)  # now blocked on the lock
        listener._on_signal(signal.SIGTERM, None)
    finally:
        held.release()
    thread.join(5.0)
    assert not thread.is_alive()
    return result


def test_a_signal_while_the_holder_takes_its_grant_leaves_it_unused(monkeypatch):
    listener = make_listener(monkeypatch)
    listener.vad = types.SimpleNamespace(reset_states=lambda: None)
    source = QuietSource()
    stopped_inside_take(monkeypatch, listener, lambda: listener._capture(source))
    assert config.read_control()["paused"] is True
    assert grant.read()["session_id"] == "unit-session"
    assert source.opens == 0


def test_a_signal_while_a_waiter_takes_its_grant_leaves_it_unused(monkeypatch):
    listener = make_listener(monkeypatch)
    result = stopped_inside_take(monkeypatch, listener, listener._wait_for_microphone)
    assert result == [None]
    assert config.read_control()["paused"] is True
    assert grant.read()["session_id"] == "unit-session"
    assert lock_is_free()


def test_the_microphone_is_not_opened_once_a_signal_has_been_seen(monkeypatch):
    listener = make_listener(monkeypatch)
    listener.vad = types.SimpleNamespace(reset_states=lambda: None)
    real = config.read_control

    def read_control():
        listener._on_signal(signal.SIGTERM, None)  # after the loop looked for one
        return real()

    monkeypatch.setattr(config, "read_control", read_control)
    source = QuietSource()
    thread = threading.Thread(target=listener._capture, args=(source,), daemon=True)
    thread.start()
    thread.join(3.0)
    assert not thread.is_alive() and source.opens == 0


# ------------------------------------- nobody new opens it on a failed lookup


class Breakable:
    """A ``ps`` for listener processes, which a test can break and mend."""

    def __init__(self, tmp_path: Path, body: str = "exit 1") -> None:
        self.flag = tmp_path / "ps-is-broken"
        self.asked = tmp_path / "ps-asked"
        self.path = tmp_path / "breakable-ps"
        self.path.write_text(
            f"#!/bin/sh\nif [ -e '{self.flag}' ]; then echo $PPID >> '{self.asked}'; "
            f'{body}; fi\nexec /bin/ps "$@"\n'
        )
        self.path.chmod(0o755)

    def session(self, world: World, name: str):
        session = world.session(name)
        session.settings["TEST_PS"] = str(self.path)
        return session

    def lookups(self, session) -> int:
        try:
            lines = self.asked.read_text().split()
        except OSError:
            return 0
        return lines.count(str(session.process.pid))


@pytest.mark.parametrize("body", BROKEN_PS.values(), ids=BROKEN_PS)
def test_a_waiter_that_cannot_check_the_target_never_opens_the_microphone(world, tmp_path, body):
    ps = Breakable(tmp_path, body)
    a = world.session("session-a").listen()
    a.wait("listening")
    c = ps.session(world, "session-c").listen()
    c.queued()
    target = a_target_that_never_queues(world)
    state = config.read_json(config.state_path(target.pid))
    config.write_json_atomic(config.state_path(target.pid), {**state, "queued": True})
    ps.flag.touch()
    began = time.monotonic()
    grant.write(target.pid, "target")  # the holder can check it, and lets go
    a.wait("standby", 10)
    time.sleep(5.0)
    assert c.events() == [] and c.status == "standby" and not lock_is_free()
    assert a.events() == ["server-start", "open", "close", "server-stop"]
    assert 1 <= ps.lookups(c) <= (time.monotonic() - began) / 2.0 + 1


def waiters_with_a_stale_grant_they_cannot_check(world: World, ps: Breakable):
    """Two waiting listeners, no holder, and a grant left by a dead one."""
    held = listen.MicLock()
    assert held.try_acquire()
    b = ps.session(world, "session-b").listen()
    c = ps.session(world, "session-c").listen()
    b.queued()
    c.queued()
    ps.flag.touch()
    a_stale_queued_target(world)
    held.release()
    return b, c


def test_nobody_serves_while_a_stale_grant_cannot_be_checked(world, tmp_path):
    ps = Breakable(tmp_path)
    began = time.monotonic()
    b, c = waiters_with_a_stale_grant_they_cannot_check(world, ps)
    time.sleep(5.0)
    assert b.events() == [] and c.events() == [] and not lock_is_free()
    for waiter in (b, c):
        assert ps.lookups(waiter) <= (time.monotonic() - began) / 2.0 + 1
    assert b.ears("pause").returncode == 0
    serving = wait_for(
        lambda: [w for w in (b, c) if w.status == "paused"], 10, "one waiter to serve, paused"
    )
    time.sleep(0.5)
    assert len(serving) == 1 and serving[0].events() == ["server-start"]
    assert grant.read() == {}
    assert [w.events() for w in (b, c) if w is not serving[0]] == [[]]


def test_a_stale_grant_is_dropped_once_lookups_work_again(world, tmp_path):
    ps = Breakable(tmp_path)
    b, c = waiters_with_a_stale_grant_they_cannot_check(world, ps)
    time.sleep(1.0)
    assert b.events() == [] and c.events() == []
    ps.flag.unlink()
    wait_for(lambda: "listening" in (b.status, c.status), 10, "one waiter to serve")
    assert grant.read() == {}
    assert world.most_devices_open_at_once() == 1


def waiting_on(listener) -> tuple[threading.Thread, list]:
    result: list = []
    thread = threading.Thread(
        target=lambda: result.append(listener._wait_for_microphone()), daemon=True
    )
    thread.start()
    return thread, result


def counted_takes(monkeypatch) -> list[str]:
    real = grant.take
    verdicts: list[str] = []

    def take(*args, **kwargs):
        verdicts.append(real(*args, **kwargs))
        return verdicts[-1]

    monkeypatch.setattr(grant, "take", take)
    return verdicts


@pytest.mark.parametrize("body", BROKEN_PS.values(), ids=BROKEN_PS)
def test_a_waiter_keeps_the_lock_while_it_cannot_check(world, monkeypatch, tmp_path, body):
    listener = make_listener(monkeypatch)
    a_stale_queued_target(world)
    stand_in_ps(monkeypatch, tmp_path, body)
    verdicts = counted_takes(monkeypatch)
    waiting, result = waiting_on(listener)
    try:
        time.sleep(1.8)
        assert waiting.is_alive() and result == [], "it must not serve"
        assert len(verdicts) == 1 and not lock_is_free()
    finally:
        listener.stop.set()
        waiting.join(8.0)


def test_a_waiter_sitting_out_takes_a_grant_that_now_names_it(world, monkeypatch, tmp_path):
    listener = make_listener(monkeypatch)
    listener.write_state("standby")
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 30.0)
    a_stale_queued_target(world)
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    waiting, result = waiting_on(listener)
    try:
        time.sleep(0.6)
        assert not lock_is_free()
        grant.write(os.getpid(), "unit-session")  # `ears resume` here
        waiting.join(3.0)
        assert result == [True]
    finally:
        listener.stop.set()
        waiting.join(3.0)
        listener._lock.release()


def test_a_waiter_looks_up_a_live_target_once_in_a_while(monkeypatch):
    listener = make_listener(monkeypatch)
    a_waiter_that_is(queued=False)
    free = watched_lookups(monkeypatch)
    waiting, _result = waiting_on(listener)
    try:
        time.sleep(1.5)
        assert len(free) == 1 and waiting.is_alive()
    finally:
        listener.stop.set()
        waiting.join(3.0)


def test_the_microphone_is_never_let_go_on_an_earlier_lookup(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_TARGET_S", 0.3)
    assert listener._lock.try_acquire()
    try:
        a_waiter_that_is(queued=True)
        assert grant.take(os.getpid(), "unit-session", leaving=lambda: False) == "other"
        monkeypatch.setattr(config, "process_start", lambda pid: "")
        assert let_go_within(listener) is False
        assert not lock_is_free()
    finally:
        listener._lock.release()


# ------------------------------------------------ what `ears resume` can say


def test_resume_says_the_move_cannot_be_confirmed_and_status_shows_it(world, tmp_path):
    ps = Breakable(tmp_path)
    a = ps.session(world, "session-a").listen()
    a.wait("listening")
    b = world.session("session-b").listen()
    b.queued()
    ps.flag.touch()
    out = b.ears("resume")
    assert out.returncode == 0, out.stderr
    assert "cannot be confirmed yet" in out.stdout and "`ears status`" in out.stdout
    assert "first in line" not in out.stdout
    assert "`ears stop`" not in out.stdout, "no session is keeping the lock"
    assert a.status == "listening" and b.events() == []
    for who in (a, b):
        assert "cannot be confirmed yet" in who.ears("status").stdout
    ps.flag.unlink()
    b.wait("listening", 10)
    assert "cannot be confirmed" not in b.ears("status").stdout


def test_a_holder_in_mid_handover_publishes_that_it_cannot_check(monkeypatch):
    listener = make_listener(monkeypatch)
    listener.write_state("standby")
    assert listener._lock.try_acquire()
    a_waiter_that_is(queued=True)
    monkeypatch.setattr(config, "process_start", lambda pid: "")
    leaving, _result = letting_go(listener)
    try:
        wait_for(
            lambda: (
                config.read_json(config.state_path(os.getpid())).get("unconfirmed")
                == grant.read()["created_at"]
            ),
            3,
            "the holder to say so",
        )
    finally:
        listener.stop.set()
        leaving.join(3.0)
        listener._lock.release()


# ------------------------------------------- a start time that was never read


@pytest.mark.parametrize("recorded", [{"process_start": ""}, {}], ids=["empty", "absent"])
def test_a_state_without_a_start_time_is_not_taken_at_its_word(world, monkeypatch, recorded):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_TARGET_S", 0.3)
    assert listener._lock.try_acquire()
    stranger = a_stale_queued_target(world)
    state = config.read_json(config.state_path(stranger))
    del state["process_start"]
    config.write_json_atomic(config.state_path(stranger), {**state, **recorded})
    try:
        assert let_go_within(listener) is False and not lock_is_free()
        grant.write(stranger, "target")
        assert grant.take(os.getpid(), "unit-session", leaving=lambda: False) == "unverified"
    finally:
        listener._lock.release()


def test_a_listener_reads_its_own_start_again_while_it_waits(monkeypatch, tmp_path):
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 0.2)
    held = listen.MicLock()
    assert held.try_acquire()
    waiting, _result = waiting_on(listener)
    state = config.state_path(os.getpid())
    try:
        wait_for(lambda: config.read_json(state).get("queued"), 5, "it to queue")
        assert config.read_json(state)["process_start"] == ""
        stand_in_ps(monkeypatch, tmp_path, 'exec /bin/ps "$@"')
        wait_for(lambda: config.read_json(state).get("process_start"), 5, "it to read its start")
    finally:
        listener.stop.set()
        waiting.join(3.0)
        held.release()


# ------------------------------------- the waiter that got the lock keeps it


@pytest.mark.parametrize("target", ["stale", "live"])
def test_an_old_listener_does_not_get_the_lock_while_the_target_cannot_be_checked(
    world, tmp_path, target
):
    """A donna 1.1.0 listener knows nothing of grants: a free lock is its
    microphone."""
    ps = Breakable(tmp_path)
    held = listen.MicLock()
    assert held.try_acquire()
    waiters = [ps.session(world, name).listen() for name in ("session-b", "session-c")]
    for waiter in waiters:
        waiter.queued()
    pollers = world.pollers(1)
    ps.flag.touch()
    if target == "stale":
        a_stale_queued_target(world)
    else:
        grant.write(a_target_that_never_queues(world).pid, "target")
    held.release()
    time.sleep(2 * grant.LOOKUP_RETRY_S + 1.0)
    assert won_by_pollers(world, pollers) == []
    assert [waiter.events() for waiter in waiters] == [[], []]
    assert not lock_is_free()


def a_waiter_keeping_the_lock(world: World, ps: Breakable):
    """The only waiting listener, handed the lock while a grant is there that it
    cannot confirm. No holder."""
    held = listen.MicLock()
    assert held.try_acquire()
    waiter = ps.session(world, "session-w").listen()
    waiter.queued()
    ps.flag.touch()
    a_stale_queued_target(world)
    held.release()
    wait_for(lambda: waiter.state().get("unconfirmed"), 10, "it to say it cannot confirm")
    time.sleep(0.3)
    return waiter


@pytest.mark.parametrize("how", ["stop", "signal"])
def test_a_stop_releases_the_kept_lock(world, monkeypatch, tmp_path, how):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 30.0)
    a_stale_queued_target(world)
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    waiting, result = waiting_on(listener)
    try:
        wait_for(lambda: listener._unconfirmed, 5, "it to find it cannot confirm")
        time.sleep(0.2)
        assert not lock_is_free(), "kept while it sits out"
        if how == "stop":
            listener.stop.set()
        else:
            listener._on_signal(signal.SIGTERM, None)
        waiting.join(5.0)
        assert result == [None] and lock_is_free()
    finally:
        listener.stop.set()
        waiting.join(3.0)


def test_a_failing_waiter_releases_the_kept_lock(world, monkeypatch, tmp_path):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 0.2)
    a_stale_queued_target(world)
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    real = grant.take
    calls: list[str] = []

    def take(*args, **kwargs):
        if calls:
            raise OSError("no more")
        calls.append(real(*args, **kwargs))
        return calls[-1]

    monkeypatch.setattr(grant, "take", take)
    caught: list[OSError] = []

    def wait() -> None:
        try:
            listener._wait_for_microphone()
        except OSError as exc:
            caught.append(exc)

    waiting = threading.Thread(target=wait, daemon=True)
    waiting.start()
    try:
        waiting.join(10.0)
        assert not waiting.is_alive(), "it had not taken again after 10 s"
        assert caught and calls == ["unverified"] and lock_is_free()
    finally:
        listener.stop.set()
        waiting.join(3.0)


def test_a_live_target_gets_the_kept_lock_within_one_retry_once_lookups_work(world, tmp_path):
    ps = Breakable(tmp_path)
    keeper = a_waiter_keeping_the_lock(world, ps)
    assert not lock_is_free(), "the waiter gave the lock back"
    target = world.session("session-b").listen()
    target.queued()
    out = target.ears("resume")
    assert "cannot be confirmed yet" in out.stdout, out.stdout
    assert "`ears stop` in the session keeping it" in out.stdout, out.stdout
    assert target.events() == [] and keeper.events() == []
    seen = ps.lookups(keeper)
    wait_for(lambda: ps.lookups(keeper) > seen, 10, "a lookup that has just failed")
    ps.flag.unlink()
    began = time.monotonic()
    wait_for(lambda: target.events("server-start"), 15, "the target to get the lock")
    delay = time.monotonic() - began
    print(f"target had the lock {delay:.2f} s after lookups worked again")
    assert delay <= grant.LOOKUP_RETRY_S + 1.0
    target.wait("listening")
    assert keeper.events() == [] and grant.read() == {}


def test_the_waiter_that_kept_the_lock_serves_once_the_grant_proves_stale(world, tmp_path):
    ps = Breakable(tmp_path)
    keeper = a_waiter_keeping_the_lock(world, ps)
    assert not lock_is_free(), "the waiter gave the lock back"
    other = ps.session(world, "session-v").listen()
    other.queued()
    ps.flag.unlink()
    keeper.wait("listening", 10)
    assert grant.read() == {} and other.events() == []


def test_status_does_not_say_another_holds_it_when_a_waiter_keeps_the_lock(world, tmp_path):
    keeper = a_waiter_keeping_the_lock(world, Breakable(tmp_path))
    first = keeper.ears("status").stdout.splitlines()[0]
    assert first.startswith("ears: waiting - keeping the microphone closed"), first
    assert "`ears pause`" in first and "another session holds" not in first
    assert "`ears stop` in the session keeping it" in first, first
    out = keeper.ears("resume")  # run where the lock is kept: nothing to confirm
    assert "listening - this session has the microphone" in out.stdout, out.stdout


def test_resume_from_no_listener_points_at_a_session_while_the_lock_is_kept(world, tmp_path):
    a_waiter_keeping_the_lock(world, Breakable(tmp_path))
    out = world.session("no-listener").ears("resume")
    assert out.returncode == 1
    assert "in the session that should hear" in out.stdout, out.stdout


@pytest.mark.parametrize("paused", [False, True], ids=["live", "paused"])
def test_a_new_session_is_not_told_it_is_live_while_the_lock_is_kept(
    world, capsys, monkeypatch, tmp_path, paused
):
    config.write_control(paused=paused)
    a_waiter_keeping_the_lock(world, Breakable(tmp_path))
    monkeypatch.setenv("CLAUDE_PID", "999999")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "newcomer")
    out = context(capsys, monkeypatch)
    assert "live" not in out["systemMessage"], out["systemMessage"]
    assert "cannot be confirmed" in out["systemMessage"]
    note = out["hookSpecificOutput"]["additionalContext"]
    assert "cannot be confirmed" in note and "`ears pause`" in note


def test_a_later_outage_of_the_lookup_is_logged_again(monkeypatch, tmp_path):
    listener = make_listener(monkeypatch)
    a_waiter_that_is(queued=False)
    said = logged(monkeypatch, listener)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 0.0)
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    script = Path(config.PS)

    def outages() -> int:
        return len([message for message in said if "cannot read when" in message])

    assert grant.live(listener.log) is None and grant.live(listener.log) is None
    assert outages() == 1
    script.write_text('#!/bin/sh\nexec /bin/ps "$@"\n')
    assert grant.live(listener.log) is not None
    script.write_text("#!/bin/sh\nexit 1\n")
    assert grant.live(listener.log) is None and grant.live(listener.log) is None
    assert outages() == 2


def test_stop_in_the_keeping_session_lets_the_target_have_it(world, tmp_path):
    keeper = a_waiter_keeping_the_lock(world, Breakable(tmp_path))
    target = world.session("session-b").listen()
    target.queued()
    assert target.ears("resume").returncode == 0
    assert keeper.ears("stop").returncode == 0
    target.wait("listening", 10)


# ------------------------------------------------ the holder vouches for the target


@pytest.mark.parametrize("body", BROKEN_PS.values(), ids=BROKEN_PS)
def test_a_waiter_that_cannot_check_does_not_keep_the_target_from_it(world, tmp_path, body):
    """The holder has just confirmed the target: the waiter ahead of it in the
    queue lets go on that, and only lets go."""
    ps = Breakable(tmp_path, body)
    a = world.session("session-a").listen()
    a.wait("listening")
    w = ps.session(world, "session-w").listen()
    w.queued()
    target = world.session("session-t").listen()
    target.queued()
    pollers = world.pollers(1)
    ps.flag.touch()
    out = target.ears("resume")
    assert out.returncode == 0, out.stderr
    target.wait("listening", 10)
    assert w.events() == [] and w.status == "standby"
    assert won_by_pollers(world, pollers) == []
    assert world.most_devices_open_at_once() == 1


def a_vouched_grant(*, queued: bool = True, age: float = 0.0, **fields) -> int:
    """A grant for another live listener, as a holder leaves it on letting go."""
    pid = a_waiter_that_is(queued)
    vouch = {"confirmed": config.process_start(pid), "confirmed_at": time.time() - age}
    config.write_json_atomic(config.grant_path(), {**grant.read(), **vouch, **fields})
    return pid


def test_the_holder_vouches_for_the_target_before_it_lets_go(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_SETTLE_S", 0.1)
    assert listener._lock.try_acquire()
    pid = a_waiter_that_is(queued=True)
    seen: list[dict] = []
    release = listener._lock.release

    def releasing() -> None:
        seen.append(grant.read())
        release()

    monkeypatch.setattr(listener._lock, "release", releasing)
    try:
        before = time.time()
        assert let_go_within(listener) is None
        assert seen[0].get("confirmed") == config.process_start(pid)
        assert before <= seen[0]["confirmed_at"] <= time.time()
        assert grant.read() == seen[0]
        grant.write(pid, "other")  # asked again: not vouched for
        assert "confirmed" not in grant.read() and "confirmed_at" not in grant.read()
        grant.pause()
        assert grant.read() == {}
    finally:
        release()


def test_a_waiter_yields_on_a_fresh_vouch_and_keeps_the_lock_after_it(monkeypatch, tmp_path):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 1.0)
    a_vouched_grant()
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    verdicts = counted_takes(monkeypatch)
    waiting, result = waiting_on(listener)
    try:
        wait_for(lambda: "other" in verdicts, 0.8, "it to yield")
        wait_for(lambda: listener._state.get("detail") == grant.KEEPING, 6, "the vouch to run out")
        assert not lock_is_free() and verdicts[-1] == "unverified"
        assert set(verdicts) == {"other", "unverified"}
        assert waiting.is_alive() and result == [], "a vouch never lets it serve"
    finally:
        listener.stop.set()
        waiting.join(3.0)


NO_VOUCH = {
    "expired": {"age": 2.1},
    "from-the-future": {"age": -5.0},
    "another-process": {"confirmed": "Thu Jan  1 00:00:00 1970"},
    "not-queued": {"queued": False},
    "not-a-time": {"confirmed_at": "now"},
}


@pytest.mark.parametrize("vouch", NO_VOUCH.values(), ids=NO_VOUCH)
def test_a_vouch_that_does_not_stand_leaves_the_lock_kept(monkeypatch, tmp_path, vouch):
    listener = make_listener(monkeypatch)
    a_vouched_grant(**vouch)
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    verdicts = counted_takes(monkeypatch)
    waiting, _result = waiting_on(listener)
    try:
        wait_for(lambda: verdicts, 5, "it to look")
        time.sleep(0.3)
        assert verdicts == ["unverified"] and not lock_is_free()
    finally:
        listener.stop.set()
        waiting.join(3.0)


def test_a_holder_never_lets_go_on_a_vouch(monkeypatch, tmp_path):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_TARGET_S", 0.3)
    assert listener._lock.try_acquire()
    a_vouched_grant()
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    try:
        assert let_go_within(listener) is False
        assert not lock_is_free()
    finally:
        listener._lock.release()


def test_a_serving_holder_does_not_start_to_hand_over_on_a_vouch(monkeypatch, tmp_path):
    listener = make_listener(monkeypatch)
    listener.vad = types.SimpleNamespace(reset_states=lambda: None)
    source = QuietSource()
    thread = threading.Thread(target=listener._capture, args=(source,), daemon=True)
    thread.start()
    try:
        wait_for(lambda: source.opens == 1, 5, "it to listen")
        a_vouched_grant()
        stand_in_ps(monkeypatch, tmp_path, "exit 1")
        time.sleep(1.0)
        assert thread.is_alive() and not listener._handing_over
        assert source.opens == 1
    finally:
        listener.stop.set()
        thread.join(3.0)


def test_a_waiter_yields_once_on_each_vouch(monkeypatch, tmp_path):
    """Getting the lock again means nobody was waiting behind: let go over and
    over, it would go to a donna 1.1.0 listener."""
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 30.0)
    a_vouched_grant()
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    verdicts = counted_takes(monkeypatch)
    waiting, _result = waiting_on(listener)
    try:
        time.sleep(1.5)
        assert verdicts == ["other", "unverified"] and not lock_is_free()
    finally:
        listener.stop.set()
        waiting.join(3.0)


@pytest.mark.parametrize("count", [2, 3])
def test_waiters_whose_lookups_time_out_do_not_use_up_the_vouch(world, tmp_path, count):
    """Each lookup that times out takes a second of the two the vouch lasts."""
    ps = Breakable(tmp_path, BROKEN_PS["times out"])
    a = world.session("session-a").listen()
    a.wait("listening")
    waiters = []
    for number in range(count):
        waiters.append(ps.session(world, f"session-w{number}").listen())
        waiters[-1].queued()
    target = world.session("session-t").listen()
    target.queued()
    pollers = world.pollers(1)
    ps.flag.touch()
    assert target.ears("resume").returncode == 0
    target.wait("listening", 10)
    assert all(waiter.events() == [] for waiter in waiters)
    assert won_by_pollers(world, pollers) == []
    assert world.most_devices_open_at_once() == 1


def test_a_waiter_that_yields_on_a_fresh_vouch_looks_nothing_up(monkeypatch, tmp_path):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 30.0)
    a_vouched_grant()
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    lookups = watched_lookups(monkeypatch)
    real = grant.take
    answers: list[tuple[str, int]] = []

    def take(*args, **kwargs):
        verdict = real(*args, **kwargs)
        answers.append((verdict, len(lookups)))  # lookups made by then
        return verdict

    monkeypatch.setattr(grant, "take", take)
    waiting, _result = waiting_on(listener)
    try:
        wait_for(lambda: len(answers) >= 2, 3, "it to take again")
        assert answers[0] == ("other", 0)
        assert answers[1] == ("unverified", 1), "the vouch is spent: looked up as before"
    finally:
        listener.stop.set()
        waiting.join(3.0)


@pytest.mark.parametrize("vouch", NO_VOUCH.values(), ids=NO_VOUCH)
def test_a_vouch_that_does_not_stand_is_looked_up_as_before(monkeypatch, tmp_path, vouch):
    listener = make_listener(monkeypatch)
    a_vouched_grant(**vouch)
    stand_in_ps(monkeypatch, tmp_path, "exit 1")
    lookups = watched_lookups(monkeypatch)
    verdicts = counted_takes(monkeypatch)
    waiting, _result = waiting_on(listener)
    try:
        wait_for(lambda: verdicts, 5, "it to look")
        assert verdicts == ["unverified"] and len(lookups) == 1
    finally:
        listener.stop.set()
        waiting.join(3.0)


# --------------------------------- nothing new opens while a grant cannot be confirmed


class SteadySource:
    """A source that delivers silence, counting how often it is opened and closed."""

    name = "stand-in"
    follows_default = False
    is_microphone = False

    def __init__(self) -> None:
        self.opens = 0
        self.closes = 0

    def open(self) -> None:
        self.opens += 1

    def close(self) -> None:
        self.closes += 1

    def read(self, timeout):
        time.sleep(0.02)
        return np.zeros(512, dtype=np.float32)


class SilentVad:
    def reset_states(self) -> None:
        pass

    def __call__(self, frame, rate):
        return np.zeros(1, dtype=np.float32)


def capturing(listener, source) -> threading.Thread:
    listener.vad = SilentVad()
    thread = threading.Thread(target=listener._capture, args=(source,), daemon=True)
    thread.start()
    return thread


def a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path, body="exit 1", live=False):
    """A grant for another listener, and a ``ps`` that fails. ``live``: the
    listener it names is alive and waiting, so that mending ``ps`` confirms it."""
    pid = a_waiter_that_is(queued=True) if live else a_stale_queued_target(world)
    stand_in_ps(monkeypatch, tmp_path, body)
    return pid


def mend_ps(monkeypatch, tmp_path) -> None:
    stand_in_ps(monkeypatch, tmp_path, 'exec /bin/ps "$@"')


def detail() -> str:
    return config.read_json(config.state_path(os.getpid())).get("detail", "")


def the_capture_holder(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(grant, "LOOKUP_RETRY_S", 0.5)
    assert listener._lock.try_acquire()
    return listener


@pytest.mark.parametrize("body", BROKEN_PS.values(), ids=BROKEN_PS)
def test_a_holder_that_is_not_listening_yet_opens_nothing_while_a_grant_cannot_be_confirmed(
    world, monkeypatch, tmp_path, body
):
    listener = the_capture_holder(monkeypatch)
    a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path, body)
    lookups = watched_lookups(monkeypatch)
    source = SteadySource()
    thread = capturing(listener, source)
    try:
        time.sleep(3.0)
        assert source.opens == 0, "it opened the microphone"
        assert thread.is_alive() and not listener._handing_over and not lock_is_free()
        assert detail() == grant.KEEPING and cli._keeping(config.listeners())
        state = config.read_json(config.state_path(os.getpid()))
        assert state["status"] == "standby" and state["unconfirmed"] == grant.read()["created_at"]
        assert 1 <= len(lookups) <= 3 + 3, "one look in a while, not at every turn"
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


def test_a_stream_that_is_running_goes_on_when_a_grant_cannot_be_confirmed(
    world, monkeypatch, tmp_path
):
    listener = the_capture_holder(monkeypatch)
    source = SteadySource()
    thread = capturing(listener, source)
    try:
        wait_for(lambda: source.opens == 1, 5, "it to listen")
        a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path)
        time.sleep(2.0)
        assert thread.is_alive() and not listener._handing_over
        assert (source.opens, source.closes) == (1, 0)
        assert detail() != grant.KEEPING
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


def test_a_source_that_is_closed_is_not_reopened_while_a_grant_cannot_be_confirmed(
    world, monkeypatch, tmp_path
):
    listener = the_capture_holder(monkeypatch)
    source = SteadySource()
    thread = capturing(listener, source)
    try:
        wait_for(lambda: source.opens == 1, 5, "it to listen")
        a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path)
        listener._reopen.set()  # a change of mode or of default device
        wait_for(lambda: source.closes == 1, 5, "it to close")
        time.sleep(2.0)
        assert source.opens == 1, "it reopened the microphone"
        assert detail() == grant.KEEPING and not lock_is_free()
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


def test_a_holder_hands_over_once_the_target_can_be_confirmed(world, monkeypatch, tmp_path):
    listener = the_capture_holder(monkeypatch)
    a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path, live=True)
    source = SteadySource()
    thread = capturing(listener, source)
    try:
        time.sleep(1.0)
        assert source.opens == 0
        mend_ps(monkeypatch, tmp_path)
        thread.join(5.0)
        assert not thread.is_alive() and listener._handing_over and source.opens == 0
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


def test_a_holder_opens_once_the_grant_proves_stale(world, monkeypatch, tmp_path):
    listener = the_capture_holder(monkeypatch)
    a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path)
    source = SteadySource()
    thread = capturing(listener, source)
    try:
        time.sleep(1.0)
        assert source.opens == 0
        mend_ps(monkeypatch, tmp_path)
        wait_for(lambda: source.opens == 1, 5, "it to open")
        assert grant.read() == {} and detail() != grant.KEEPING
        assert config.read_json(config.state_path(os.getpid()))["status"] == "listening"
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


GRANT_RESOLVED = {
    "pause": ("paused", 0),
    "withdrawn": ("listening", 1),
    "naming-it": ("listening", 1),
}


@pytest.mark.parametrize("how", GRANT_RESOLVED)
def test_a_holder_opens_as_control_says_once_the_grant_is_gone(world, monkeypatch, tmp_path, how):
    listener = the_capture_holder(monkeypatch)
    listener.write_state("standby")
    a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path)
    source = SteadySource()
    thread = capturing(listener, source)
    status, opens = GRANT_RESOLVED[how]
    try:
        time.sleep(1.0)
        assert source.opens == 0
        if how == "pause":
            grant.pause()  # `ears pause`
        elif how == "withdrawn":
            grant.cancel()
        else:
            grant.write(os.getpid(), "unit-session")  # `ears resume` here
        wait_for(
            lambda: config.read_json(config.state_path(os.getpid())).get("status") == status,
            5,
            f"status {status}",
        )
        time.sleep(0.6)
        assert source.opens == opens and detail() != grant.KEEPING
        assert grant.read() == {}
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


def test_a_retried_open_is_not_made_on_an_old_look_at_the_grant(world, monkeypatch, tmp_path):
    """An open fails; the grant that cannot be confirmed appears just after the
    loop last looked at it, and the retry is due before it looks again."""
    listener = the_capture_holder(monkeypatch)
    monkeypatch.setattr(listen, "OPEN_BACKOFF_S", 0.1, raising=False)

    class FailsOnce(SteadySource):
        def open(self) -> None:
            self.opens += 1
            if self.opens == 1:
                a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path)
                raise audio.SourceError("no device yet")

    source = FailsOnce()
    thread = capturing(listener, source)
    try:
        wait_for(lambda: source.opens == 1, 5, "the first open")
        time.sleep(1.5)
        assert source.opens == 1, "it opened again with the grant there"
        assert detail() == grant.KEEPING and thread.is_alive() and not lock_is_free()
        mend_ps(monkeypatch, tmp_path)  # the grant proves stale
        wait_for(lambda: source.opens == 2, 5, "the retry")
        assert grant.read() == {}
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


class FailsFirstOpen(SteadySource):
    """Its first open fails after a moment, as a busy device does; counts the calls."""

    def __init__(self, slow: float = 0.15) -> None:
        super().__init__()
        self.slow = slow
        self.calls = 0
        self.failed_at = 0.0

    def open(self) -> None:
        self.calls += 1
        if self.calls == 1:
            time.sleep(self.slow)
            self.failed_at = time.monotonic()
            raise audio.SourceError("busy")
        self.opens += 1


@pytest.mark.parametrize("command", ["a grant that cannot be confirmed", "ears pause"])
def test_a_retried_open_follows_a_fresh_look_at_control_at_codexs_timings(
    world, monkeypatch, tmp_path, command
):
    """The first open fails at 0.15 s; the last look at control is the one before
    it; a command lands 1.9 s later, 0.1 s before the retry, and the next look
    would be 5 s away: the retry must look first."""
    listener = the_capture_holder(monkeypatch)
    monkeypatch.setattr(listen, "OPEN_BACKOFF_S", 2.0, raising=False)
    monkeypatch.setattr(listen, "CONTROL_POLL_S", 5.0, raising=False)
    source = FailsFirstOpen()
    thread = capturing(listener, source)
    try:
        wait_for(lambda: source.failed_at, 5, "the first open to fail")
        time.sleep(max(0.0, source.failed_at + 1.9 - time.monotonic()))
        if command == "ears pause":
            grant.pause()
        else:
            a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path)
        time.sleep(1.0)  # the retry was due 0.1 s after the command
        assert source.calls == 1, "it opened again on an old look at control"
        assert thread.is_alive() and not lock_is_free()
        state = config.read_json(config.state_path(os.getpid()))
        if command == "ears pause":
            assert state["status"] == "paused"
        else:
            assert state["status"] == "standby" and state["detail"] == grant.KEEPING
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


def test_the_kept_state_is_shown_again_when_a_pause_is_lifted(world, monkeypatch, tmp_path):
    """Kept closed, then `ears pause` (the state says paused), then `ears resume`
    in another session whose target cannot be confirmed: the state must say kept
    again, not stay paused."""
    listener = the_capture_holder(monkeypatch)
    target = a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path)
    source = SteadySource()
    thread = capturing(listener, source)
    try:
        wait_for(lambda: detail() == grant.KEEPING, 5, "the kept state")
        grant.pause()
        wait_for(
            lambda: config.read_json(config.state_path(os.getpid())).get("status") == "paused",
            5,
            "paused",
        )
        with grant._locked():  # the pause lifted and a new grant, as one step
            config.write_control(paused=False)
            config.write_json_atomic(
                config.grant_path(),
                {"pid": target, "session_id": "target", "created_at": time.time()},
            )
        wait_for(lambda: detail() == grant.KEEPING, 5, "the kept state again")
        assert source.opens == 0 and not lock_is_free()
        state = config.read_json(config.state_path(os.getpid()))
        assert state["status"] == "standby" and state["unconfirmed"] == grant.read()["created_at"]
    finally:
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


def test_a_stop_during_the_starting_write_opens_nothing(world, monkeypatch, tmp_path):
    """Kept closed; the grant proves stale; the state write that announces the
    open is held; a stop arrives, as the signal handler records it; the write
    finishes. Nothing slow may sit between the last stop check and the open."""
    listener = the_capture_holder(monkeypatch)
    a_grant_that_cannot_be_confirmed(world, monkeypatch, tmp_path)
    real_write = listener.write_state
    held, release = threading.Event(), threading.Event()

    def write_state(status=None, **extra):
        if status == "starting":
            held.set()
            release.wait(5.0)
        real_write(status, **extra)

    monkeypatch.setattr(listener, "write_state", write_state)
    source = SteadySource()
    thread = capturing(listener, source)
    try:
        wait_for(lambda: detail() == grant.KEEPING, 5, "the kept state")
        mend_ps(monkeypatch, tmp_path)  # the grant proves stale: the open is next
        wait_for(held.is_set, 5, "the starting write")
        listener._on_signal(signal.SIGTERM, None)  # all the handler does
        release.set()
        thread.join(3.0)
        assert not thread.is_alive(), "the capture loop did not end"
        assert source.opens == 0, "it opened the microphone after a stop"
    finally:
        release.set()
        listener.stop.set()
        thread.join(3.0)
        listener._lock.release()


# ------------------------------------------------------------ mute and handover


class Unpressed:
    """Stands in for MuteSwitch."""

    def clear(self) -> None:
        pass


def a_muted_holder(monkeypatch) -> listen.Listener:
    listener = make_listener(monkeypatch)
    listener.mute = Unpressed()
    listener._mute()
    assert listener._lock.try_acquire()
    return listener


def test_a_mute_ends_when_the_microphone_has_moved(monkeypatch):
    listener = a_muted_holder(monkeypatch)
    monkeypatch.setattr(listen, "HANDOVER_SETTLE_S", 0.1)
    a_waiter_that_is(queued=True)
    assert let_go_within(listener) is None
    assert listener.muted is False
    state = config.read_json(config.state_path(os.getpid()))
    assert state["status"] == "standby" and state["muted"] is False


def test_a_mute_stays_when_the_handover_is_called_off(monkeypatch):
    listener = a_muted_holder(monkeypatch)
    try:
        a_waiter_that_is(queued=False)
        monkeypatch.setattr(listen, "HANDOVER_TARGET_S", 0.2)
        assert let_go_within(listener) is False  # expired: it serves again
        assert listener.muted is True
    finally:
        listener._lock.release()


# --------------------------------------------------- `ears mic off` during an open


class SlowSource(SteadySource):
    """A source whose ``open()`` does not return until the test lets it."""

    def __init__(self) -> None:
        super().__init__()
        self.entered = threading.Event()
        self.proceed = threading.Event()

    def open(self) -> None:
        self.entered.set()
        assert self.proceed.wait(10)
        super().open()


def test_mic_off_is_not_reported_until_an_open_under_way_has_been_undone(monkeypatch, capsys):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "CONTROL_POLL_S", 30.0)  # the next poll is far off
    statuses = []
    written = listener.write_state

    def write_state(status=None, **extra):
        statuses.append(status)
        return written(status, **extra)

    listener.write_state = write_state
    listener.write_state("starting")
    source = SlowSource()
    thread = capturing(listener, source)
    codes: list[int] = []
    switch = threading.Thread(target=lambda: codes.append(cli.main(["mic", "off"])), daemon=True)
    try:
        assert source.entered.wait(5)
        switch.start()
        switch.join(1.0)
        assert switch.is_alive(), "reported off while the device was opening"
        source.proceed.set()
        switch.join(5.0)
        assert codes == [0]
        assert source.closes >= source.opens == 1
        assert "listening" not in statuses
        assert config.read_json(config.state_path(os.getpid()))["device_open"] is False
    finally:
        source.proceed.set()
        listener.stop.set()
        thread.join(3.0)


def test_a_pause_just_before_the_open_keeps_the_device_closed(monkeypatch):
    listener = make_listener(monkeypatch)
    monkeypatch.setattr(listen, "CONTROL_POLL_S", 30.0)
    written = listener.write_state

    def write_state(status=None, **extra):
        if listener._device_open:  # said "opening": a pause lands now
            grant.pause()
        return written(status, **extra)

    listener.write_state = write_state
    source = SteadySource()
    thread = capturing(listener, source)
    try:
        wait_for(lambda: detail_status() == "paused", 5, "it to say paused")
        assert source.opens == 0
    finally:
        listener.stop.set()
        thread.join(3.0)


def detail_status() -> str:
    return config.read_json(config.state_path(os.getpid())).get("status", "")
