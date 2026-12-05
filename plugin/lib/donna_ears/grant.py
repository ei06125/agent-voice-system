"""Which listener `ears resume` gave the microphone to.

``run/mic-grant.json`` names one waiting listener. While it stands, a holder
that reads it hands the microphone over, and any other waiting listener that
gets ``mic.lock`` lets go of it again. The listener it names removes it once it
holds the lock. A grant for a listener that can no longer use it (gone, or not
one that knows about grants) is stale, and whoever reads it removes it.

Every read-then-change happens under ``run/grant.lock``, so that removing an
old grant cannot remove a newer one. So does every write of ``control.json``,
by the listener or a command: each replaces the whole file, and `ears pause`
must not be undone by one that read it earlier. The lock does not re-enter;
inside it, write with ``config.write_control``. Where both are held,
``mic.lock`` is taken first: never wait for it inside this one. Never use this
module from a signal handler.

Standard library only: the CLI imports it.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable

from . import config
from .lock import FileLock

# Written into a listener's state file. A listener without it (donna 1.1.0)
# neither hands the microphone over nor takes a grant.
PROTOCOL = 2

UNATTENDED = "unattended session"  # the state detail of a listener that never listens


@contextlib.contextmanager
def _locked():
    lock = FileLock(config.grant_lock_path())
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


def read() -> dict:
    return config.read_json(config.grant_path())


def names(granted: dict, pid: int, session_id: str) -> bool:
    return granted.get("pid") == pid and granted.get("session_id") == session_id


def understands(state: dict) -> bool:
    """Whether a listener's state is that of one that knows about grants."""
    try:
        return int(state.get("protocol") or 0) >= PROTOCOL
    except (TypeError, ValueError):
        return False


def _usable(granted: dict) -> bool:
    try:
        pid = int(granted.get("pid") or 0)
    except (TypeError, ValueError):
        return False
    if not config.pid_alive(pid):
        return False
    state = config.read_json(config.state_path(pid))
    # A killed listener leaves its state behind, and its pid may be given to an
    # unrelated process.
    recorded = state.get("process_start")
    started = config.process_start(pid) if recorded else ""
    if started and started != recorded:
        return False
    return (
        understands(state)
        and names(granted, pid, str(state.get("session_id")))
        and state.get("detail") != UNATTENDED
    )


def _remove() -> None:
    config.grant_path().unlink(missing_ok=True)


def _current(log: logging.Logger | None) -> dict | None:
    """The grant that stands, dropping a stale one. Call under ``_locked``."""
    granted = read()
    if not granted:
        return None
    if _usable(granted):
        return granted
    if log:
        log.info("grant: stale (listener pid %s cannot use it): removed", granted.get("pid"))
    _remove()
    return None


def live(log: logging.Logger | None = None) -> dict | None:
    if not config.grant_path().exists():
        return None  # the common case, several times a second: no lock needed
    with _locked():
        return _current(log)


def write(pid: int, session_id: str) -> None:
    """Give the microphone to this listener; the latest grant wins."""
    with _locked():
        config.write_json_atomic(
            config.grant_path(), {"pid": pid, "session_id": session_id, "created_at": time.time()}
        )


def take(pid: int, session_id: str, log: logging.Logger | None = None) -> str:
    """For a listener that holds ``mic.lock``: may it use the microphone?

    ``"mine"``: the grant named it; it is used up and the microphone unpaused.
    ``"other"``: the microphone is for someone else. ``"none"``: no grant.
    """
    if not config.grant_path().exists():
        return "none"
    with _locked():
        granted = _current(log)
        if granted is None:
            return "none"
        if not names(granted, pid, session_id):
            return "other"
        config.write_control(paused=False)
        _remove()
        return "mine"


def let_go(
    pid: int,
    session_id: str,
    release: Callable[[], None],
    *,
    leaving: Callable[[], bool],
    overdue: Callable[[dict], bool],
    log: logging.Logger | None = None,
) -> str:
    """For the holder, its device closed: call ``release`` on ``mic.lock`` only
    if, at this very moment, the grant names another listener that is waiting
    for it. Anything else would give the microphone to whoever came first.

    ``"released"``. ``"wait"``: it names one that is not waiting yet.
    ``"expired"``: ``overdue`` says that one has had long enough; the grant is
    withdrawn. ``"mine"``: it names the holder, and is used up. ``"leaving"``:
    it names a holder that is ending, and is left unused. ``"none"``: there is
    no grant any more.
    """
    with _locked():
        granted = _current(log)
        if granted is None:
            return "none"
        if names(granted, pid, session_id):
            if leaving():
                return "leaving"  # a departing listener unpauses nothing
            config.write_control(paused=False)
            _remove()
            return "mine"
        if not config.read_json(config.state_path(granted["pid"])).get("queued"):
            if not overdue(granted):
                return "wait"
            _remove()
            return "expired"
        release()
        return "released"


def start_session(session_id: str, **switches: object) -> None:
    """Give a session that starts serving its configured switches, unless they
    are already this session's. ``paused`` is not one of them."""
    with _locked():
        if config.read_json(config.control_path()).get("session") != session_id:
            config.write_control(session=session_id, **switches)


def set_control(**changes: object) -> None:
    """A runtime switch set by a command."""
    with _locked():
        config.write_control(**changes)


def pause() -> None:
    """`ears pause`: the latest command wins, so a grant not yet used is void."""
    with _locked():
        _remove()
        config.write_control(paused=True)


def resume_holder() -> None:
    """`ears resume` in the holder's own session."""
    with _locked():
        _remove()
        config.write_control(paused=False)


def cancel(pid: int | None = None) -> None:
    """Remove the grant; with ``pid``, only if it names that listener."""
    if not config.grant_path().exists():
        return
    with _locked():
        if pid is None or read().get("pid") == pid:
            _remove()
