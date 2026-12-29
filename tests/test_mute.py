"""The mute press: what is heard while muted goes nowhere, and the pill says so.

No microphone and no headphones: the source and the switch are stand-ins.
"""

from __future__ import annotations

import io
import logging
import os
import time
import types

import numpy as np
import pytest

from donna_ears import config, events, grant, indicator, listen, mute

LOG = logging.getLogger("mute-test")
LOG.addHandler(logging.NullHandler())


class Switch:
    """Stands in for MuteSwitch."""

    def __init__(self):
        self.wanted = False
        self.started = 0

    def start(self):
        self.started += 1

    def poll(self):
        return self.wanted

    def clear(self):
        self.wanted = False


class Mic:
    """Plays a script: each step runs, then one frame is read."""

    is_microphone = True
    follows_default = False
    name = "AirPods"

    def __init__(self, listener, steps):
        self.listener = listener
        self.steps = list(steps)
        self.opens = 0

    def open(self):
        self.opens += 1

    def close(self):
        pass

    def read(self, timeout=0.25):  # noqa: ARG002
        if not self.steps:
            self.listener.stop.set()
            return None
        level = self.steps.pop(0)()
        return np.full(512, level, dtype=np.float32)


class Vad:
    """Hears speech in any frame that is not silent, and records what it is given."""

    def __init__(self):
        self.heard = []

    def __call__(self, frame, rate):  # noqa: ARG002
        self.heard.append(round(float(frame[0]), 1))
        return np.array([1.0 if frame[0] else 0.0])

    def reset_states(self):
        pass


# ----------------------------------------------------------------------------
@pytest.fixture
def listener(monkeypatch):
    """A listener whose capture loop can run on stand-ins."""
    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "mute-session")
    monkeypatch.setattr(listen, "CONTROL_POLL_S", 0.0)
    args = types.SimpleNamespace(input_file=None, fast=False, exit_at_eof=False)
    made = listen.Listener(config.load(), args, events.EventWriter(io.StringIO()), LOG)
    made.vad = Vad()
    made.mute = Switch()
    return made


# ----------------------------------------------------------------------------
def say(level, before=lambda: None):
    """A step that runs ``before`` and then hears ``level``."""

    def step():
        before()
        return level

    return step


# ----------------------------------------------------------------------------
def test_nothing_heard_while_muted_reaches_speech_detection(listener):
    switch = listener.mute
    listener._capture(
        Mic(
            listener,
            [
                *[say(0.1)] * 20,
                say(0.2, lambda: setattr(switch, "wanted", True)),
                *[say(0.2)] * 20,
                say(0.3, lambda: setattr(switch, "wanted", False)),
                *[say(0.3)] * 5,
            ],
        )
    )
    assert set(listener.vad.heard) == {0.1, 0.3}
    assert switch.started == 1
    before = listener._stt_queue.get_nowait()  # what was said before the press is kept
    assert np.concatenate(before.frames).max() == pytest.approx(0.1)


# ----------------------------------------------------------------------------
def test_the_state_says_muted_and_a_command_undoes_it(listener):
    seen = []

    def look():
        seen.append(config.listeners()[0]["muted"])

    listener._capture(
        Mic(
            listener,
            [
                say(0.1, lambda: setattr(listener.mute, "wanted", True)),
                say(0.2, look),
                say(0.2, lambda: (time.sleep(0.01), grant.resume_holder())),
                say(0.3, look),
                say(0.3, look),
            ],
        )
    )
    assert seen[0] is True and seen[-1] is False
    assert listener.mute.wanted is False


# ----------------------------------------------------------------------------
def test_a_mute_survives_a_change_of_device_but_not_a_pause(listener):
    states = []

    def look():
        states.append(listener.muted)

    source = Mic(
        listener,
        [
            say(0.1, lambda: setattr(listener.mute, "wanted", True)),
            say(0.2, listener._reopen.set),
            say(0.2, look),
            say(0.2, look),
            say(0.2, lambda: config.write_control(paused=True)),
        ],
    )
    real_wait = listener.stop.wait

    def wait(seconds):  # the paused loop: look, then let it open again
        look()
        config.write_control(paused=False)
        return real_wait(0)

    listener.stop.wait = wait
    listener._capture(source)
    assert states[:2] == [True, True] and states[-1] is False
    assert source.opens == 3


# ----------------------------------------------------------------------------
def test_silence_while_muted_is_not_reported_as_a_missing_permission(listener, monkeypatch):
    listener.mute.wanted = True
    clock = iter(np.arange(0.0, 10_000.0, 1.0))
    monkeypatch.setattr(listen.time, "monotonic", lambda: float(next(clock)))
    problems = []
    listener.error_once = lambda key, _message: problems.append(key)
    listener._capture(Mic(listener, [say(0.0)] * 30))
    assert "silent" not in problems


# ----------------------------------------------------------------------------
def test_the_pill_says_muted_and_says_on_before_anything_is_heard(listener):
    journal = []

    class Widget:
        def alive(self):
            return True

        def command(self, line, expect, timeout):  # noqa: ARG002
            journal.append((line, expect, listener.muted))
            return True

    shown_by = indicator.Indicator(
        {"indicator": "on", "indicator_title": "ears"}, LOG, launch=lambda _log: Widget()
    )
    shown_by.set_muted(True)
    assert journal == []  # hidden: nothing to change
    shown_by.set_muted(False)
    shown_by.show()
    listener.indicator = shown_by
    listener._mute()
    listener._unmute()
    assert journal == [
        ("on\tears · mic on", "on", False),
        ("muted\tears · muted", "muted", True),
        ("on\tears · mic on", "on", True),
    ]


# ----------------------------------------------------------------------------
def test_without_the_api_the_listener_goes_on_unmuted(monkeypatch):
    monkeypatch.setattr(mute.sys, "platform", "darwin")
    monkeypatch.setitem(__import__("sys").modules, "AVFAudio", None)  # the import fails
    switch = mute.MuteSwitch(True, LOG)
    switch.start()
    assert switch.poll() is False
    switch.clear()


# ----------------------------------------------------------------------------
@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="needs macOS")
def test_macos_reports_a_mute_to_the_switch():
    """The real API, muted from code. It opens no microphone."""
    switch = mute.MuteSwitch(True, LOG)
    switch.start()
    if switch._application is None:
        pytest.skip("needs macOS 14")
    assert switch._observer is not None  # without it macOS turns the press down
    switch._application.setInputMuted_error_(True, None)
    assert switch.poll() is True
    switch.clear()
    assert switch.poll() is False
    assert not switch._application.isInputMuted()


# ----------------------------------------------------------------------------
def test_a_new_default_input_is_noticed_while_muted(listener, monkeypatch):
    listener.mute.wanted = True
    clock = iter(np.arange(0.0, 10_000.0, 1.0))
    monkeypatch.setattr(listen.time, "monotonic", lambda: float(next(clock)))
    monkeypatch.setattr(listen.audio, "probe_default_input", lambda: "Desk Mic")
    source = Mic(listener, [say(0.0)] * 30)
    source.follows_default = True
    listener._capture(source)
    deadline = time.time() + 5
    while source.opens < 2 and listener._probing.is_set() and time.time() < deadline:
        time.sleep(0.01)
    assert source.opens > 1 or listener._reopen.is_set()
    assert listener.muted


# ----------------------------------------------------------------------------
def test_a_refused_handler_leaves_the_press_unavailable(monkeypatch):
    """PyObjC gives these selectors' NSError pointer no direction, so they
    return the BOOL alone, not ``(ok, error)``."""

    class Application:
        def setInputMuteStateChangeHandler_error_(self, handler, error):  # noqa: ARG002
            return False

    modules = __import__("sys").modules
    avf = types.ModuleType("AVFAudio")
    avf.AVAudioApplication = types.SimpleNamespace(sharedInstance=Application)
    avf.AVAudioApplicationInputMuteStateChangeNotification = "changed"
    foundation = types.ModuleType("Foundation")
    foundation.NSDate = foundation.NSNotificationCenter = None
    foundation.NSDefaultRunLoopMode = foundation.NSRunLoop = None
    monkeypatch.setattr(mute.sys, "platform", "darwin")
    monkeypatch.setitem(modules, "AVFAudio", avf)
    monkeypatch.setitem(modules, "Foundation", foundation)
    switch = mute.MuteSwitch(True, LOG)
    switch.start()
    assert switch._application is None and switch._enabled is False


# ----------------------------------------------------------------------------
@pytest.mark.skipif(__import__("sys").platform != "darwin", reason="needs macOS")
@pytest.mark.parametrize("name", ["setInputMuteStateChangeHandler_error_", "setInputMuted_error_"])
def test_the_mute_selectors_return_a_bool_alone(name):
    """What ``MuteSwitch`` relies on, read from the bridge's metadata."""
    avf = pytest.importorskip("AVFAudio")
    method = getattr(avf.AVAudioApplication, name, None)
    if method is None:
        pytest.skip("needs macOS 14")
    metadata = method.__metadata__()
    assert metadata["retval"]["type"] == b"Z"
    assert metadata["arguments"][-1]["type"] == b"^@"  # o^@ would add the error to the result
