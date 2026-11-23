"""The on-screen microphone indicator.

Its rule is the mirror of the listener's: the microphone is never open without
the pill, and the pill never outlives the microphone. The widget here is a
stand-in except in the last tests, which run the real program without ever
asking it to show anything.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import time
import types

import pytest

from donna_ears import audio, config, indicator, listen

LOG = logging.getLogger("indicator-test")
LOG.addHandler(logging.NullHandler())
ON = "on\tAgent Voice System · mic on"


class FakeWidget:
    def __init__(self, journal, answers=True):
        self.journal = journal
        self.answers = answers
        self.running = True

    def alive(self):
        return self.running

    def command(self, line, expect, timeout):  # noqa: ARG002
        self.journal.append(line)
        return self.answers and self.running

    def kill(self):
        self.running = False
        self.journal.append("killed")


class FakeMic:
    is_microphone = True
    follows_default = True

    def __init__(self, journal, fails=False):
        self.journal = journal
        self.fails = fails
        self.name = ""

    def open(self):
        self.journal.append("mic open")
        if self.fails:
            raise audio.SourceError("no device")
        self.name = "Desk Mic"

    def read(self, timeout=0.25):  # noqa: ARG002
        return None

    def close(self):
        self.journal.append("mic close")


@pytest.fixture(autouse=True)
def on_a_mac(monkeypatch):
    monkeypatch.setattr(indicator.sys, "platform", "darwin")


def make(journal, setting="on", answers=True, broken=False):
    widgets = []

    def launch(log):  # noqa: ARG001
        if broken:
            raise indicator.IndicatorError("no compiler")
        journal.append("launch")
        widgets.append(FakeWidget(journal, answers))
        return widgets[-1]

    made = indicator.Indicator(dict(config.load(), indicator=setting), LOG, launch=launch)
    return made, widgets


# ------------------------------------------------------------------ settings


def test_it_is_on_unless_switched_off_and_never_off_a_mac(monkeypatch):
    assert config.load()["indicator"] == "on"
    assert indicator.mode({"indicator": "on"}) == "on"
    assert indicator.mode({"indicator": "False"}) == "off"
    assert indicator.mode({"indicator": "require"}) == "require"
    monkeypatch.setattr(indicator.sys, "platform", "linux")
    assert indicator.mode({"indicator": "require"}) == "off"


def test_the_title_is_a_setting_and_the_pill_always_says_the_microphone_is_on():
    assert indicator.Indicator({"indicator_title": "ears"}, LOG).text == "ears · mic on"
    assert indicator.Indicator({"indicator_title": " "}, LOG).text == "Mic on"


# ------------------------------------------------- microphone open => pill up


def test_the_pill_goes_up_before_the_microphone_opens_and_down_after_it_closes():
    journal = []
    shown_by, _ = make(journal)
    source = indicator.GuardedSource(FakeMic(journal), shown_by)
    source.open()
    assert journal == ["launch", ON, "mic open"]
    assert shown_by.shown and shown_by.status() == "shown"
    source.close()
    assert journal[-2:] == ["mic close", "off"]
    assert not shown_by.shown


def test_a_microphone_that_fails_to_open_takes_the_pill_down_again():
    journal = []
    shown_by, _ = make(journal)
    source = indicator.GuardedSource(FakeMic(journal, fails=True), shown_by)
    with pytest.raises(audio.SourceError):
        source.open()
    assert journal[-1] == "off" and not shown_by.shown


def test_a_pill_that_died_is_brought_back_while_the_microphone_is_open():
    journal = []
    shown_by, widgets = make(journal)
    indicator.GuardedSource(FakeMic(journal), shown_by).open()
    assert shown_by.ensure() and journal.count("launch") == 1
    widgets[0].running = False
    assert shown_by.ensure()
    assert journal.count("launch") == 2 and journal[-1] == ON


def test_a_widget_that_does_not_answer_is_not_counted_as_shown():
    journal = []
    shown_by, _ = make(journal, answers=False)
    assert not shown_by.show()
    assert not shown_by.shown and shown_by.status().startswith("failed")
    assert journal.count("launch") == 2 and journal.count("killed") == 2  # one retry


def test_a_pill_that_will_not_hide_is_killed_rather_than_left_up():
    journal = []
    shown_by, widgets = make(journal)
    shown_by.show()
    widgets[0].answers = False
    shown_by.hide()
    assert not widgets[0].running and not shown_by.shown


def test_without_the_pill_the_microphone_still_opens_by_default():
    journal = []
    shown_by, _ = make(journal, broken=True)
    indicator.GuardedSource(FakeMic(journal), shown_by).open()
    assert "mic open" in journal
    assert shown_by.status() == "failed: no compiler"


def test_when_required_the_microphone_stays_closed_without_the_pill():
    journal = []
    shown_by, _ = make(journal, setting="require", broken=True)
    with pytest.raises(audio.SourceError, match="indicator"):
        indicator.GuardedSource(FakeMic(journal), shown_by).open()
    assert "mic open" not in journal


# ------------------------------------------------------------- the listener


@pytest.fixture
def listener(monkeypatch):
    import io

    from donna_ears import events

    monkeypatch.setenv("CLAUDE_PID", str(os.getpid()))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "unit-session")
    args = types.SimpleNamespace(input_file=None, fast=False, exit_at_eof=False)
    stream = io.StringIO()
    made = listen.Listener(config.load(), args, events.EventWriter(stream), LOG)
    made.stream = stream
    return made


def test_the_model_is_told_when_the_microphone_is_open_without_the_pill(listener):
    listener.indicator, _ = make([], broken=True)
    listener._check_indicator()
    assert "OPEN WITHOUT IT" in listener.stream.getvalue()
    assert not listener._reopen.is_set()
    listener.write_state("listening")
    state = config.read_json(config.state_path(os.getpid()))
    assert state["indicator"] == "failed: no compiler"


def test_when_required_losing_the_pill_closes_the_microphone(listener):
    listener.indicator, _ = make([], setting="require", broken=True)
    listener._check_indicator()
    assert listener._reopen.is_set()
    assert "being closed" in listener.stream.getvalue()


def test_a_healthy_pill_is_not_news(listener):
    listener.indicator, _ = make([])
    listener.indicator.show()
    listener._check_indicator()
    assert listener.stream.getvalue() == ""


def test_a_listener_without_a_microphone_has_no_indicator(listener):
    assert listener.indicator is None
    listener._check_indicator()
    listener.write_state("starting")
    assert config.read_json(config.state_path(os.getpid()))["indicator"] == "off"


# ------------------------------------------------------- the real program
# Never told "on": nothing appears on screen.

needs_swift = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("swiftc"), reason="needs macOS and swiftc"
)


@pytest.fixture(scope="module")
def binary(tmp_path_factory):
    target = tmp_path_factory.mktemp("indicator") / "indicator"
    subprocess.run(
        ["swiftc", "-O", "-o", str(target), str(indicator.source_path())], check=True, timeout=180
    )
    return target


def gone(pid, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not config.pid_alive(pid):
            return True
        time.sleep(0.1)
    return False


@needs_swift
def test_the_program_answers_and_exits_when_the_pipe_closes(binary):
    widget = indicator.Widget(binary)
    assert widget.command("off", "off", 10.0)
    widget._process.stdin.close()
    assert widget._process.wait(5.0) == 0


@needs_swift
def test_the_program_does_not_outlive_a_parent_that_was_killed(binary, tmp_path):
    """The parent dies holding the pipe, and a sibling keeps the pipe open: the
    widget must still notice that its parent is gone."""
    script = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([{str(binary)!r}], stdin=subprocess.PIPE)\n"
        "s = subprocess.Popen(['sleep', '20'], stdin=p.stdin)\n"
        "print(p.pid, s.pid, flush=True)\n"
        "time.sleep(60)\n"
    )
    parent = subprocess.Popen([sys.executable, "-c", script], stdout=subprocess.PIPE, text=True)
    sibling_pid = 0
    try:
        widget_pid, sibling_pid = map(int, parent.stdout.readline().split())
        time.sleep(1.0)
        assert config.pid_alive(widget_pid)
        parent.kill()
        parent.wait(5.0)
        assert gone(widget_pid)
    finally:
        parent.kill()
        if sibling_pid:
            try:
                os.kill(sibling_pid, 15)
            except OSError:
                pass


@needs_swift
def test_the_build_is_cached_under_the_state_directory(binary, monkeypatch):
    target = indicator.binary_path()
    assert str(target).startswith(os.environ["DONNA_HOME"])
    target.parent.mkdir(parents=True)
    shutil.copy(binary, target)
    monkeypatch.setattr(indicator, "find_swiftc", lambda: pytest.fail("rebuilt a cached binary"))
    assert indicator.build(LOG) == target
