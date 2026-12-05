"""Which listener `ears resume` gave the microphone to.

``run/mic-grant.json`` names one waiting listener. While it stands, a holder
that reads it hands the microphone over, and any other waiting listener that
gets ``mic.lock`` lets go of it again. The listener it names removes it once it
holds the lock. A grant for a listener that can no longer use it (gone, or not
one that knows about grants) is stale, and whoever reads it removes it.

A grant counts for another listener only once the process it names is confirmed
to be the one that wrote the state: its pid may since have been given to an
unrelated process. While that cannot be told, nobody hands over or yields to it.
The lookup runs ``ps``, which can stall, so never inside ``run/grant.lock``.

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

LOOKUP_RETRY_S = 2.0  # after a failed lookup, how long before it is tried again
_failed: tuple[tuple, float] = ((), 0.0)  # the grant that could not be checked, until when
_reported = False  # a lookup that fails is logged once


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


def _remove() -> None:
    config.grant_path().unlink(missing_ok=True)


def _pid(granted: dict) -> int:
    try:
        return int(granted.get("pid") or 0)
    except (TypeError, ValueError):
        return 0


def _state_of(granted: dict) -> dict:
    return config.read_json(config.state_path(_pid(granted)))


def _identity(state: dict) -> tuple:
    """What of a listener's state decides whether, and how, it is checked."""
    keys = ("protocol", "session_id", "detail", "process_start")
    return (*(state.get(key) for key in keys), bool(state.get("queued")))


def _judge(granted: dict, state: dict, me: tuple[int, str] | None, started: str) -> str:
    """``"usable"``, ``"stale"``, ``"unverified"`` or ``"none"`` (no grant).
    ``started`` is when the process it names started, "" if not known."""
    if not granted:
        return "none"
    pid = _pid(granted)
    if not (
        config.pid_alive(pid)
        and understands(state)
        and names(granted, pid, str(state.get("session_id")))
        and state.get("detail") != UNATTENDED
    ):
        return "stale"
    recorded = state.get("process_start")
    if not recorded or (me and names(granted, *me)):  # nothing to doubt about oneself
        return "usable"
    if not started:
        return "unverified"
    return "usable" if started == recorded else "stale"


def _look_up(granted: dict, log: logging.Logger | None) -> str:
    """When the process the grant names started, "" if that cannot be told.
    Call without ``grant.lock``."""
    global _failed, _reported
    pid = _pid(granted)
    key = (pid, granted.get("created_at"))
    if _failed[0] == key and time.monotonic() < _failed[1]:
        return ""
    started = config.process_start(pid)
    if not started:
        _failed = (key, time.monotonic() + LOOKUP_RETRY_S)
        if log and not _reported and config.pid_alive(pid):
            _reported = True
            log.warning(
                "grant: cannot read when pid %s started (%s): not handing the microphone to it",
                pid,
                config.PS,
            )
    return started


@contextlib.contextmanager
def _standing(me: tuple[int, str] | None, log: logging.Logger | None, *, if_queued: bool = False):
    """``grant.lock`` held, yield the grant, the state of the listener it names
    and the verdict on them (``_judge``), a stale grant already removed.

    The process is looked up before the lock is taken; what was looked at is
    then read again, and the whole thing redone if it changed. ``me`` is the
    listener asking, which need not look itself up. ``if_queued``: only a
    listener that is waiting for the microphone needs to be looked up.
    """
    while True:
        seen = read()
        state = _state_of(seen)
        wanted = not if_queued or state.get("queued")
        started = ""
        if wanted and _judge(seen, state, me, "") == "unverified":
            started = _look_up(seen, log)
        with _locked():
            granted = read()
            now = _state_of(granted)
            if granted != seen or _identity(now) != _identity(state):
                continue
            verdict = _judge(granted, now, me, started)
            if verdict == "stale":
                if log:
                    log.info(
                        "grant: stale (listener pid %s cannot use it): removed", granted.get("pid")
                    )
                _remove()
                granted = {}
            yield granted, now, verdict
            return


def live(log: logging.Logger | None = None) -> dict | None:
    """The grant that stands, dropping a stale one."""
    if not config.grant_path().exists():
        return None  # the common case, several times a second: no lock needed
    with _standing(None, log) as (granted, _state, verdict):
        return granted if verdict == "usable" else None


def awaiting_another(pid: int, session_id: str) -> bool:
    """Whether a grant still names another process that is running. It is not
    checked further: this only decides when to queue for the microphone again."""
    granted = read()
    return bool(granted) and not names(granted, pid, session_id) and config.pid_alive(_pid(granted))


def write(pid: int, session_id: str) -> None:
    """Give the microphone to this listener; the latest grant wins."""
    with _locked():
        config.write_json_atomic(
            config.grant_path(), {"pid": pid, "session_id": session_id, "created_at": time.time()}
        )


def take(
    pid: int,
    session_id: str,
    log: logging.Logger | None = None,
    *,
    leaving: Callable[[], bool],
) -> str:
    """For a listener that holds ``mic.lock``: may it use the microphone?

    ``"mine"``: the grant named it; it is used up and the microphone unpaused.
    ``"leaving"``: it names a listener that is ending, and is left unused.
    ``"other"``: the microphone is for someone else. ``"none"``: no grant that
    can be acted on.
    """
    if not config.grant_path().exists():
        return "none"
    with _standing((pid, session_id), log) as (granted, _state, verdict):
        if verdict != "usable":
            return "none"
        if not names(granted, pid, session_id):
            return "other"
        if leaving():
            return "leaving"  # a departing listener unpauses nothing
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

    ``"released"``. ``"wait"``: it names one that is not waiting yet, or that
    cannot be checked. ``"expired"``: ``overdue`` says that one has had long
    enough; the grant is withdrawn. ``"mine"``: it names the holder, and is
    used up. ``"leaving"``: it names a holder that is ending, and is left
    unused. ``"none"``: there is no grant any more.
    """
    with _standing((pid, session_id), log, if_queued=True) as (granted, state, verdict):
        if not granted:
            return "none"
        if names(granted, pid, session_id):
            if leaving():
                return "leaving"  # a departing listener unpauses nothing
            config.write_control(paused=False)
            _remove()
            return "mine"
        if verdict != "usable" or not state.get("queued"):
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
