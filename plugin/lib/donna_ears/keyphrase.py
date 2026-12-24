"""The key phrase: an utterance that is only the phrase runs a configured command.

Standard library only.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
import threading
import time
from collections.abc import Callable, Mapping

_APOSTROPHE = re.compile(r"['’]")
_NOT_WORD = re.compile(r"[^\w\s]")
# Speech recognition writes a number as it pleases. Only what a round number of
# thousands needs is handled: "3000", "3,000", "3.000", "3 000" and "three
# thousand" are one token, for one to nine thousand. Anything else is compared
# as written.
_UNITS = ("one", "two", "three", "four", "five", "six", "seven", "eight", "nine")
_SPOKEN_THOUSANDS = re.compile(rf"\b({'|'.join(_UNITS)}) thousand\b")
_GROUPED_THOUSANDS = re.compile(r"\b(\d{1,3}) 000\b")  # the separator is a space by now


# What the command does not inherit: the listener's own Python (`uv run
# --script` sets the first three and puts the environment's bin on PATH), this
# Claude Code session, which the command outlives, and this listener's settings.
_NOT_INHERITED = (
    "VIRTUAL_ENV",
    "UV",
    "UV_RUN_RECURSION_DEPTH",
    "CLAUDECODE",
    "DONNA_EARS_STARTED",
    "DONNA_APP_PID",
    "PYTHONDONTWRITEBYTECODE",  # set by the app
)
_NOT_INHERITED_PREFIXES = ("CLAUDE_", "EARS_")


def command_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """The environment ``wake_command`` runs in."""
    kept = {
        name: value
        for name, value in environ.items()
        if name not in _NOT_INHERITED and not name.startswith(_NOT_INHERITED_PREFIXES)
    }
    venv = environ.get("VIRTUAL_ENV")
    if venv and "PATH" in kept:
        ours = os.path.normpath(os.path.join(venv, "bin"))
        kept["PATH"] = os.pathsep.join(
            entry
            for entry in kept["PATH"].split(os.pathsep)
            if not entry or os.path.normpath(entry) != ours
        )
    return kept


def normalise(text: str) -> str:
    """Case, punctuation, spacing and the spelling of thousands removed."""
    text = _NOT_WORD.sub(" ", _APOSTROPHE.sub("", text.casefold()))
    text = " ".join(text.split())
    text = _SPOKEN_THOUSANDS.sub(lambda m: f"{_UNITS.index(m[1]) + 1}000", text)
    return _GROUPED_THOUSANDS.sub(r"\g<1>000", text)


def matches(heard: str, phrase: str) -> bool:
    """Whether the whole utterance is the phrase, nothing more and nothing less."""
    wanted = normalise(phrase)
    return bool(wanted) and normalise(heard) == wanted


class KeyPhrase:
    """What hearing the phrase does: run ``wake_command``, at most once per cooldown.

    Called from the transcription worker only. Nothing said, nothing the command
    prints and nothing of the command line goes to the log or the event stream.
    """

    def __init__(
        self,
        cfg: dict,
        log: logging.Logger,
        report_error: Callable[[str, str], object],
        notice: Callable[[str], object],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.phrase = str(cfg["wake_phrase"])
        self._command = str(cfg["wake_command"])
        self._cooldown_s = float(cfg["wake_cooldown_s"])
        self._log = log
        self._report_error = report_error
        self._notice = notice
        self._clock = clock
        self._ran_at = float("-inf")
        self.count = 0  # times the phrase was heard

    def matches(self, heard: str) -> bool:
        return matches(heard, self.phrase)

    def trigger(self) -> None:
        """The phrase was heard. Returns without waiting for the command."""
        self.count += 1
        if not self._command:
            self._log.info("wake: detected action=none")
            return
        now = self._clock()
        if now - self._ran_at < self._cooldown_s:
            self._log.info("wake: detected action=cooldown")
            return
        try:
            argv = shlex.split(self._command)
            if not argv:
                self._cannot_start("empty command")
                return
            child = self._start(argv)
        except (OSError, ValueError) as exc:
            self._cannot_start(type(exc).__name__)
            return
        self._ran_at = now
        self._log.info("wake: detected action=command")
        self._notice("key phrase heard: ran wake_command")
        threading.Thread(target=self._reap, args=(child,), name="wake", daemon=True).start()

    @staticmethod
    def _start(argv: list[str]) -> subprocess.Popen:
        # The listener's stdout is the event stream, its descriptors include the
        # microphone lock and the indicator's pipes, and the end of a session
        # signals its process group: the command gets none of the three.
        return subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            # Not the session's project directory, which the command line
            # should not be resolved against.
            cwd=os.path.expanduser("~"),
            env=command_environment(os.environ),
        )

    def _cannot_start(self, kind: str) -> None:
        # Logged every time: the report is not repeated for a while.
        self._log.info("wake: detected action=failed")
        self._report_error("wake", f"cannot start the key phrase command ({kind})")

    def _reap(self, child: subprocess.Popen) -> None:
        # A daemon thread: the listener never waits for the command to leave.
        status = child.wait()
        self._log.info("wake: command exited status=%s", status)
        # Negative: ended by a signal, as when the user stops something that
        # was meant to keep running. Logged above, and not a failure.
        if status > 0:
            self._report_error("wake", f"the key phrase command failed (exit status {status})")
