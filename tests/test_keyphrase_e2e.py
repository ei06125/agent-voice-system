"""The key phrase end to end: synthesised speech through the real listener.

The command is the stand-in from test_keyphrase.py, so nothing real is
launched. Skipped where test_pipeline.py is.
"""

from __future__ import annotations

import os
import subprocess

import pytest

from test_keyphrase import stand_in  # noqa: F401 - a fixture
from test_pipeline import listen, pytestmark, start, stop, wait_for  # noqa: F401

PHRASE = "I love you 3000"
HEARD = "[ears] key phrase heard: ran wake_command\n"


def synthesise(path, voice: str) -> None:
    subprocess.run(["say", "-v", voice, "-o", str(path), PHRASE], check=True, timeout=60)


@pytest.fixture(params=["Samantha", "Daniel"])
def phrase(request, tmp_path):
    installed = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=60)
    if request.param not in [line.split()[0] for line in installed.stdout.splitlines() if line]:
        pytest.skip(f"the macOS voice {request.param} is not installed")
    path = tmp_path / "phrase.aiff"
    synthesise(path, request.param)
    return path


def test_the_spoken_phrase_runs_the_command_and_nothing_else(donna_home, phrase, stand_in):  # noqa: F811
    result = listen(donna_home, phrase, "--fast", EARS_WAKE_COMMAND=stand_in.command())
    assert result.returncode == 0, result.stderr
    assert result.stdout == HEARD
    (run,) = stand_in.settled(1)
    # What `uv run --script` and the session set for the listener stays with it.
    ours = {"VIRTUAL_ENV", "UV", "UV_RUN_RECURSION_DEPTH", "CLAUDE_PID", "EARS_MODEL"}
    assert not ours & set(run["names"])
    assert "/uv/environments" not in run["env"]["PATH"]
    assert not list((donna_home / "ears" / "sessions").glob("*.jsonl"))
    log = (donna_home / "ears" / "ears.log").read_text()
    assert "wake: detected action=command" in log
    assert "love you" not in log.lower()


def test_what_the_phrase_started_outlives_the_session(donna_home, phrase, stand_in):  # noqa: F811
    """The end of a session signals the listener's process group. What the
    phrase started (a dashboard, say) is not part of it."""
    process = start(donna_home, phrase, EARS_WAKE_COMMAND=stand_in.command(sleep=60))
    try:
        (run,) = wait_for(stand_in.runs, 90, "the command to run")
        began_in = os.getpgid(run["pid"])
        stop(process)
        assert process.returncode == 0
        assert began_in != process.pid
        os.kill(run["pid"], 0)  # still running
    finally:
        stop(process)
