"""The app that hosts the listeners, end to end, with recordings for a microphone.

The app under test is built ad hoc under another bundle identifier and never
asks for the microphone. What matters most is that no listener survives the
session, the client or the app it belongs to.
"""

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / "plugin" / "bin" / "ears"
MODEL = Path("~/.donna/models/ggml-large-v3-turbo.bin").expanduser()

sys.path.insert(0, str(REPO / "plugin" / "lib"))
import app_client  # noqa: E402

needs_app = pytest.mark.skipif(
    sys.platform != "darwin"
    or not all(shutil.which(name) for name in ("swiftc", "whisper-server", "uv", "say"))
    or not MODEL.exists(),
    reason="needs macOS, swiftc, whisper-server, uv, say and the speech model",
)


# ----------------------------------------------------------------------------
@pytest.fixture(scope="module")
def app(tmp_path_factory):
    """Build the app once."""
    out = tmp_path_factory.mktemp("app")
    subprocess.run(
        [REPO / "scripts/build-app.sh", "--output", out, "--bundle-id", "local.donna.test-app"],
        check=True,
        env={**os.environ, "SIGN_IDENTITY": "-"},
        capture_output=True,
    )
    return out / "DraftEARs.app"


# ----------------------------------------------------------------------------
@pytest.fixture
def home(app):
    """A DONNA_HOME that uses the app; its path fits in a socket address."""
    path = Path(tempfile.mkdtemp(prefix="donna-", dir="/tmp"))
    (path / "app-path").write_text(str(app))
    yield path
    pid = app_pid(path)
    if alive(pid):
        os.kill(pid, signal.SIGTERM)
        wait_for(lambda: not alive(pid), 15, "the app to quit")
    shutil.rmtree(path)


# ----------------------------------------------------------------------------
def alive(pid: int) -> bool:
    """Return whether process ``pid`` exists."""
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    return pid > 0


# ----------------------------------------------------------------------------
def app_pid(home: Path) -> int:
    """Return the pid of the last app that served ``home``, 0 if none did."""
    try:
        return int((home / "ears/run/app.lock").read_text() or 0)
    except OSError:
        return 0


# ----------------------------------------------------------------------------
def wait_for(predicate, timeout: float, what: str):
    """Return the first true value of ``predicate``; fail after ``timeout`` seconds."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    pytest.fail(f"timed out after {timeout}s waiting for {what}")


# ----------------------------------------------------------------------------
def listening(home: Path) -> dict:
    """Return the state of a listener that is listening, {} when there is none."""
    for path in (home / "ears/run").glob("listener-*.json"):
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        if state.get("status") == "listening" and alive(state["pid"]):
            return state
    return {}


# ----------------------------------------------------------------------------
def session(home: Path, wav: Path) -> subprocess.Popen:
    """Start `ears listen` as a session does, hearing ``wav``."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("EARS_", "CLAUDE_"))}
    env.update(
        DONNA_HOME=str(home),
        EARS_MODEL=str(MODEL),
        EARS_INPUT_FILE=str(wav),
        CLAUDE_PID=str(os.getpid()),
        CLAUDE_CODE_SESSION_ID="app-session",
    )
    return subprocess.Popen(
        [LAUNCHER, "listen"], stdout=subprocess.PIPE, env=env, start_new_session=True
    )


# ----------------------------------------------------------------------------
@pytest.fixture(scope="module")
def speech(tmp_path_factory):
    """A recording of one sentence."""
    folder = tmp_path_factory.mktemp("speech")
    subprocess.run(
        ["say", "-o", folder / "a.wav", "--data-format=LEI16@16000", "Turn on the kitchen light."],
        check=True,
    )
    return folder / "a.wav"


# ----------------------------------------------------------------------------
@needs_app
def test_a_session_hears_through_the_app_and_a_killed_client_ends_the_listener(home, speech):
    client = session(home, speech)
    assert b"kitchen" in client.stdout.readline().lower()
    state = listening(home)
    assert state["app_pid"] == app_pid(home)
    assert state["claude_pid"] == os.getpid()
    client.kill()
    client.wait()
    wait_for(lambda: not alive(state["pid"]), 10, "the listener to stop")
    wait_for(lambda: not alive(state["whisper_pid"]), 5, "the speech server to stop")
    assert alive(app_pid(home))


# ----------------------------------------------------------------------------
@needs_app
def test_a_killed_app_takes_the_listener_with_it_and_is_opened_again(home, speech):
    client = session(home, speech)
    first = wait_for(lambda: listening(home), 60, "the first listener")
    os.kill(first["app_pid"], signal.SIGKILL)
    wait_for(lambda: not alive(first["pid"]), 10, "the orphaned listener to stop")
    second = wait_for(lambda: listening(home), 60, "a listener in a new app")
    assert second["app_pid"] != first["app_pid"]
    client.send_signal(signal.SIGSTOP)  # or it would open the app once more
    os.kill(second["app_pid"], signal.SIGTERM)  # quitting stops the listener first
    wait_for(lambda: not alive(second["app_pid"]), 10, "the app to quit")
    assert not alive(second["pid"])
    client.kill()
    client.wait()


# ----------------------------------------------------------------------------
@needs_app
def test_stopping_the_listener_ends_the_client_and_an_idle_app_exits(home, speech, app):
    subprocess.run(
        ["open", "-n", "-g", "--env", f"DONNA_HOME={home}", "--env", "DONNA_APP_IDLE_S=3",
         "--env", "DONNA_APP_ASK=0", app],
        check=True,
    )  # fmt: skip
    wait_for(lambda: (home / "ears/run/app.sock").exists(), 15, "the app")
    client = session(home, speech)
    state = wait_for(lambda: listening(home), 60, "the listener")
    os.kill(state["pid"], signal.SIGTERM)  # what `ears stop` does
    assert client.wait(timeout=15) == 0
    wait_for(lambda: not alive(state["app_pid"]), 10, "the idle app to exit")


# ----------------------------------------------------------------------------
@needs_app
def test_an_app_opened_by_the_user_stays_with_nobody_connected(home, app):
    subprocess.run(
        ["open", "-n", "-g", "--env", f"DONNA_HOME={home}", "--env", "DONNA_APP_IDLE_S=1",
         "--env", "DONNA_APP_ASK=0", "--env", "DONNA_APP_STAY=1", app],
        check=True,
    )  # fmt: skip
    wait_for(lambda: (home / "ears/run/app.sock").exists(), 15, "the app")
    time.sleep(4)
    assert alive(app_pid(home))


# ----------------------------------------------------------------------------
def _run(monkeypatch, capfd, *chunks: bytes) -> tuple:
    """Run the client's relay against an app that sends ``chunks`` and hangs up."""
    monkeypatch.setenv("CLAUDE_PID", "42")
    ours, theirs = socket.socketpair()
    with ours:
        for chunk in chunks:
            theirs.sendall(chunk)
        theirs.shutdown(socket.SHUT_WR)
        status = app_client.relay(ours)
        sent = json.loads(theirs.recv(65536))
    theirs.close()
    return status, sent, capfd.readouterr().out


# ----------------------------------------------------------------------------
def test_the_client_prints_events_and_keeps_the_exit_status_to_itself(monkeypatch, capfd):
    status, sent, out = _run(monkeypatch, capfd, b"[heard] a\n[he", b"ard] b\n\0exit 75\n")
    assert (status, out) == (75, "[heard] a\n[heard] b\n")
    assert sent["env"]["CLAUDE_PID"] == "42"


# ----------------------------------------------------------------------------
def test_a_connection_lost_without_a_status_means_the_app_went_away(monkeypatch, capfd):
    assert _run(monkeypatch, capfd, b"[heard] a\n")[0] is None


# ----------------------------------------------------------------------------
def test_an_uninstalled_app_is_not_opened_again(donna_home, monkeypatch, capfd):
    registered = donna_home / "app-path"
    registered.write_text("/Applications/Stand-in.app\n")
    opened, links = [], []

    class Link:
        def __init__(self, *args):
            pass

        def connect(self, path):
            if not links:
                links.append(path)
                return
            raise OSError("nobody there")

        def close(self):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    def uninstalled(link):  # noqa: ARG001
        registered.unlink()
        return None  # the app went away

    monkeypatch.setattr(app_client.socket, "socket", Link)
    monkeypatch.setattr(app_client, "relay", uninstalled)
    monkeypatch.setattr(app_client, "open_app", opened.append)
    monkeypatch.setattr(app_client, "CONNECT_S", 1.0)
    assert app_client.main() == 0
    assert opened == []
    assert "was removed" in capfd.readouterr().out
