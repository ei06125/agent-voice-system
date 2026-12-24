"""Which listener `ears resume` gave the microphone to.

``run/mic-grant.json`` names one waiting listener. While it stands, a holder
that reads it hands the microphone over, and any other waiting listener that
gets ``mic.lock`` lets go of it again. The listener it names removes it once it
holds the lock. A grant for a listener that can no longer use it (gone, or not
one that knows about grants) is stale, and whoever reads it removes it.

A grant counts for another listener only once the process it names is confirmed
to be the one that wrote the state: its pid may since have been given to an
unrelated process. While that cannot be told, no listener that knows about
grants opens the microphone anew: the holder keeps it as it is (a stream that
is running goes on, a closed one is not opened) and does not hand over, and a
waiting listener does not serve. The waiting one that got ``mic.lock``
keeps it, its device closed: free, it would go to a donna 1.1.0 listener, which
knows nothing of grants. The lookup runs ``ps``, which can stall, so never
inside ``run/grant.lock``.

A holder that lets go writes into the grant that it has just confirmed the
target. A waiting listener that cannot look for itself may then, once and
within ``LOOKUP_RETRY_S``, let ``mic.lock`` go so that the target gets it, and
does nothing else on that word.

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

# The state detail of a waiting listener that holds ``mic.lock``, device closed.
KEEPING = (
    "keeping the microphone closed: the session `ears resume` named cannot be confirmed "
    "(`ears pause` withdraws that; `ears stop` in the session keeping it lets go)"
)

LOOKUP_RETRY_S = 2.0  # how long a lookup stands, before the process is asked about again
_looked: tuple[tuple, float, str] = ((), 0.0, "")  # the grant, until when, what was read
_reported = False  # a lookup that fails is logged once, until one works again
_yielded: tuple = ()  # the vouch this process has let ``mic.lock`` go on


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
    if me and names(granted, *me):  # nothing to doubt about oneself
        return "usable"
    recorded = state.get("process_start")
    if not recorded or not started:
        return "unverified"
    return "usable" if started == recorded else "stale"


def _look_up(granted: dict, log: logging.Logger | None, *, fresh: bool) -> str:
    """When the process the grant names started, "" if that cannot be told.
    Call without ``grant.lock``.

    What was read stands for ``LOOKUP_RETRY_S``, so that listeners that look
    several times a second do not run ``ps`` each time. With ``fresh``, only a
    failure stands: an earlier success must not be what lets the microphone go.
    """
    global _looked, _reported
    pid = _pid(granted)
    key = (pid, granted.get("created_at"))
    looked, until, started = _looked
    if looked == key and time.monotonic() < until and not (fresh and started):
        return started
    started = config.process_start(pid)
    _looked = (key, time.monotonic() + LOOKUP_RETRY_S, started)
    if started:
        _reported = False
    elif log and not _reported and config.pid_alive(pid):
        _reported = True
        log.warning(
            "grant: cannot read when pid %s started (%s): not handing the microphone to it",
            pid,
            config.PS,
        )
    return started


def _vouched(granted: dict, state: dict) -> bool:
    """Whether the holder confirmed this grant's target a moment ago (``let_go``),
    and the target's state still says what it did then."""
    recorded = state.get("process_start")
    confirmed_at = granted.get("confirmed_at")
    return (
        bool(recorded)
        and granted.get("confirmed") == recorded
        and bool(state.get("queued"))
        and isinstance(confirmed_at, float)
        and 0 <= time.time() - confirmed_at < LOOKUP_RETRY_S
    )


def _vouch_key(granted: dict) -> tuple:
    return (granted.get("created_at"), granted.get("confirmed_at"))


def _may_yield(granted: dict, state: dict) -> bool:
    """Whether a waiting listener may let ``mic.lock`` go on the holder's word:
    once each time it is given. Getting the lock again means that nobody was
    waiting behind it, and free, it would go to a donna 1.1.0 listener."""
    return _vouch_key(granted) != _yielded and _vouched(granted, state)


@contextlib.contextmanager
def _standing(
    me: tuple[int, str] | None,
    log: logging.Logger | None,
    *,
    releasing: bool = False,
    waiting: bool = False,
):
    """``grant.lock`` held, yield the grant, the state of the listener it names
    and the verdict on them (``_judge``), a stale grant already removed.

    The process is looked up before the lock is taken; what was looked at is
    then read again, and the whole thing redone if it changed. ``me`` is the
    listener asking, which need not look itself up. ``releasing``: the caller
    may let go of the microphone, so only a listener that is waiting for it is
    looked up, and afresh. ``waiting``: the caller may yield on the holder's
    word (``_may_yield``); the word is read first, so that a lookup that stalls
    cannot use it up.
    """
    while True:
        seen = read()
        state = _state_of(seen)
        wanted = state.get("process_start") and (not releasing or state.get("queued"))
        started = ""
        if (
            wanted
            and not (waiting and _may_yield(seen, state))
            and _judge(seen, state, me, "") == "unverified"
        ):
            started = _look_up(seen, log, fresh=releasing)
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
    waiting: bool = False,
) -> str:
    """For a listener that holds ``mic.lock``: may it use the microphone?

    ``"mine"``: the grant named it; it is used up and the microphone unpaused.
    ``"leaving"``: it names a listener that is ending, and is left unused.
    ``"other"``: the microphone is for someone else. ``"unverified"``: it names
    someone else who cannot be confirmed; a waiting listener keeps the lock and
    does not serve, and a holder does not hand over. ``"none"``: no grant.

    ``waiting``: the caller is not serving, only waiting for the microphone. It
    gets ``"other"``, not ``"unverified"``, once while the holder's word that it
    confirmed the target is fresh.
    """
    if not config.grant_path().exists():
        return "none"
    global _yielded
    with _standing((pid, session_id), log, waiting=waiting) as (granted, state, verdict):
        if verdict == "unverified":
            if waiting and _may_yield(granted, state):
                _yielded = _vouch_key(granted)
                return "other"
            return "unverified"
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

    ``"released"``. ``"wait"``: it names one that is not waiting yet.
    ``"unverified"``: it names one that is waiting but cannot be confirmed; as
    with ``"wait"``, ask again. ``"expired"``: ``overdue`` says that one has had long
    enough; the grant is withdrawn. ``"mine"``: it names the holder, and is
    used up. ``"leaving"``: it names a holder that is ending, and is left
    unused. ``"none"``: there is no grant any more.
    """
    with _standing((pid, session_id), log, releasing=True) as (granted, state, verdict):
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
                return "unverified" if state.get("queued") else "wait"
            _remove()
            return "expired"
        # A waiting listener that cannot look the target up may get the lock
        # first: this tells it to let go (``take``).
        with contextlib.suppress(OSError):
            config.write_json_atomic(
                config.grant_path(),
                {**granted, "confirmed": state.get("process_start"), "confirmed_at": time.time()},
            )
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
    """`ears resume` in the holder's own session. It undoes a mute press too."""
    with _locked():
        _remove()
        config.write_control(paused=False, unmute_at=time.time())


def cancel(pid: int | None = None) -> None:
    """Remove the grant; with ``pid``, only if it names that listener."""
    if not config.grant_path().exists():
        return
    with _locked():
        if pid is None or read().get("pid") == pid:
            _remove()
