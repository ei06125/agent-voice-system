"""The session's side of the app: `ears listen` when the app is installed.

It connects to the app, which runs the listener under its own microphone
permission, and copies what the listener prints to stdout. The connection is
also the lifeline: when this process ends, however it ends, the app stops the
listener. If the app goes away (an upgrade, say), it is opened again. Once
it has been uninstalled, this ends instead.

Standard library only: it runs under a bare ``python3``.
"""

# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
# Dependencies
# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time

from donna_ears import config, events

# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
# Implementation
# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡

EXIT_FATAL = 75
EXIT_MARK = b"\0exit "  # how the app reports the listener's exit status
CONNECT_S = 30.0  # how long to keep trying to reach the app
OPEN_AGAIN_S = 4.0  # an app that was just quitting needs opening again
QUICK_S = 10.0  # a connection lost sooner than this counts as a failure
MAX_QUICK_FAILURES = 5
PASSED_ON = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_SESSION_ATTENDED")


# ----------------------------------------------------------------------------
def request() -> bytes:
    """Return the line that tells the app which session this is."""
    env = {name: os.environ[name] for name in PASSED_ON if name in os.environ}
    env.update((k, v) for k, v in os.environ.items() if k.startswith("EARS_"))
    env["CLAUDE_PID"] = os.environ.get("CLAUDE_PID") or str(os.getppid())
    env.setdefault("CLAUDE_CODE_SESSION_ID", f"manual-{os.getpid()}")
    return json.dumps({"env": env}).encode() + b"\n"


# ----------------------------------------------------------------------------
def open_app(app: str) -> None:
    """Start ``app`` through LaunchServices, so that it is its own responsible process.

    Always a new instance: a second one for the same DONNA_HOME exits at once.
    """
    subprocess.run(
        ["/usr/bin/open", "-n", "-g", "--env", f"DONNA_HOME={config.home()}", app],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=20,
        check=False,
    )


# ----------------------------------------------------------------------------
def connect() -> socket.socket | None:
    """Return a connection to the app, opening it if needed.

    None if it never answers, or as soon as it is no longer installed: what
    scripts/install.sh recorded is read again before each try.
    """
    deadline = time.monotonic() + CONNECT_S
    open_at = 0.0
    while time.monotonic() < deadline:
        app = config.app_path()
        if not app:
            return None
        link = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            link.connect(str(config.app_socket_path()))
            return link
        except OSError:
            link.close()
        if time.monotonic() >= open_at:
            try:
                open_app(app)
            except (OSError, subprocess.SubprocessError):
                pass
            open_at = time.monotonic() + OPEN_AGAIN_S
        time.sleep(0.1)
    return None


# ----------------------------------------------------------------------------
def relay(link: socket.socket) -> int | None:
    """Copy events to stdout until the connection ends.

    Returns the listener's exit status, or None when the app went away first.
    """
    pending = b""
    try:
        link.sendall(request())
    except OSError:
        return None
    while True:
        try:
            chunk = link.recv(65536)
        except OSError:
            return None
        if not chunk:
            return None
        *lines, pending = (pending + chunk).split(b"\n")
        shown = [line for line in lines if not line.startswith(EXIT_MARK)]
        if shown:
            try:
                sys.stdout.buffer.write(b"\n".join(shown) + b"\n")
                sys.stdout.buffer.flush()
            except (OSError, ValueError):
                return 0  # nobody is reading the events any more
        for line in lines:
            if line.startswith(EXIT_MARK):
                return int(line[len(EXIT_MARK) :])


# ----------------------------------------------------------------------------
def main() -> int:
    """Serve this session until its listener ends. Returns the exit status."""
    config.ensure_dirs()
    failures = 0
    while True:
        link = connect()
        if link is None:
            app = config.app_path()
            if not app:
                print("[ears] the voice app was removed, so this session has stopped listening.")
                return 0
            print(
                f"{events.ERROR_PREFIX}the voice app did not start ({app}). Open it by hand, "
                "or run scripts/install.sh again, then restart the session.",
                flush=True,
            )
            return EXIT_FATAL
        started = time.monotonic()
        with link:
            status = relay(link)
        if status is not None:
            return status
        failures = failures + 1 if time.monotonic() - started < QUICK_S else 0
        if failures >= MAX_QUICK_FAILURES:
            print(
                f"{events.ERROR_PREFIX}the voice app keeps stopping. Details: "
                f"{config.ears_dir() / 'app.log'}",
                flush=True,
            )
            return EXIT_FATAL
        time.sleep(0.5)


if __name__ == "__main__":
    code = main()
    try:
        sys.stdout.flush()
    except (OSError, ValueError):
        pass
    os._exit(code)
