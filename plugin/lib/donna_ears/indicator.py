"""The on-screen microphone indicator (macOS).

A small pill floats above every window for exactly as long as the listener has
the microphone open, so the user is never heard without seeing that they are.

The pill is a tiny native program (``indicator.swift``, compiled once and
cached under ``~/.donna/ears/bin``). The listener starts it and holds the
writing end of a pipe to it:

* it starts hidden and shows only on the listener's ``on``, sent just before
  the microphone is opened, and hides on ``off``, sent just after it is closed;
* ``muted`` shows it too, saying that what the open microphone hears is dropped;
* it answers each command, so "shown" here means the window really was put on
  screen, not that a line was written;
* it exits when the pipe closes. That needs no teardown code in the listener,
  so it holds however the listener dies: a signal, a crash, ``os._exit``.

The other direction, the microphone being open with no pill, is what
``Indicator.ensure`` and the ``require`` setting are for.

Standard library only, like everything the light commands may import.
"""

from __future__ import annotations

import hashlib
import os
import select
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import config
from .audio import SourceError

BUILD_TIMEOUT_S = 180.0
ACK_TIMEOUT_S = 3.0


class IndicatorError(RuntimeError):
    pass


def mode(cfg: dict) -> str:
    """off | on (best effort, complain loudly) | require (no pill, no microphone)."""
    if sys.platform != "darwin":
        return "off"
    value = str(cfg.get("indicator", "on")).strip().lower()
    if value in ("off", "false", "0", "no"):
        return "off"
    return "require" if value in ("require", "required") else "on"


def source_path() -> Path:
    return Path(__file__).with_name("indicator.swift")


def binary_path() -> Path:
    """Named after the source it was built from: an edit means a rebuild."""
    digest = hashlib.sha256(source_path().read_bytes()).hexdigest()[:16]
    return config.ears_dir() / "bin" / f"indicator-{digest}"


def find_swiftc() -> str | None:
    if sys.platform != "darwin":
        return None
    # Without the developer tools /usr/bin/swiftc is a stub that opens an
    # "install the command line tools" dialog. Ask first.
    try:
        tools = subprocess.run(["xcode-select", "-p"], capture_output=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if tools.returncode != 0:
        return None
    return shutil.which("swiftc")


def build(log) -> Path:
    """The compiled indicator, building it first if this source never was."""
    target = binary_path()
    if os.access(target, os.X_OK):
        return target
    swiftc = find_swiftc()
    if not swiftc:
        raise IndicatorError("the Swift compiler is missing (xcode-select --install)")
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    scratch = target.with_name(f"{target.name}.{os.getpid()}.tmp")
    started = time.monotonic()
    try:
        result = subprocess.run(
            [swiftc, "-O", "-o", str(scratch), str(source_path())],
            capture_output=True,
            text=True,
            timeout=BUILD_TIMEOUT_S,
            check=False,
        )
        if result.returncode != 0:
            raise IndicatorError(f"it did not compile: {result.stderr.strip()[-300:]}")
        os.replace(scratch, target)
    except (OSError, subprocess.SubprocessError) as exc:
        raise IndicatorError(f"it could not be compiled: {exc}") from exc
    finally:
        try:
            scratch.unlink()
        except OSError:
            pass
    log.info("indicator built in %.1fs: %s", time.monotonic() - started, target.name)
    for old in target.parent.glob("indicator-*"):
        if old != target and old.suffix != ".tmp":
            try:
                old.unlink()
            except OSError:
                pass
    return target


class Widget:
    """One running indicator process."""

    def __init__(self, binary: Path) -> None:
        # Its own pipes, never ours: the listener's stdout is the event stream.
        # Same process group as the listener, so the end of a session takes it
        # down even before the pipe closes.
        self._process = subprocess.Popen(
            [str(binary)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            bufsize=0,
            cwd=str(config.ears_dir()),
        )

    def alive(self) -> bool:
        return self._process.poll() is None

    def command(self, line: str, expect: str, timeout: float) -> bool:
        """Send one command; True once the widget confirms it took effect."""
        try:
            self._process.stdin.write((line + "\n").encode())
        except (OSError, ValueError):
            return False
        descriptor = self._process.stdout.fileno()
        deadline = time.monotonic() + timeout
        seen = b""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            ready, _, _ = select.select([descriptor], [], [], remaining)
            if not ready:
                return False
            try:
                chunk = os.read(descriptor, 256)
            except OSError:
                return False
            if not chunk:
                return False
            seen += chunk
            answers = seen.split(b"\n")[:-1]
            if answers and answers[-1] == expect.encode():
                return True

    def kill(self) -> None:
        try:
            self._process.kill()
            self._process.wait(1.0)
        except (OSError, subprocess.SubprocessError):
            pass
        for pipe in (self._process.stdin, self._process.stdout):
            try:
                pipe.close()
            except OSError:
                pass


def launch(log) -> Widget:
    try:
        return Widget(build(log))
    except OSError as exc:
        raise IndicatorError(f"it could not be started: {exc}") from exc


class Indicator:
    """Shows and hides the pill, and keeps it alive while it should be shown.

    ``show``, ``hide`` and ``ensure`` belong to the capture thread. ``prepare``
    builds and starts the widget on a thread of its own, so the first build
    overlaps the speech model loading instead of delaying the microphone.
    """

    def __init__(self, cfg: dict, log, launch=launch, stopping=lambda: False) -> None:
        self.mode = mode(cfg)
        self.required = self.mode == "require"
        title = " ".join(str(cfg.get("indicator_title") or "").split())[:40]
        self.text = f"{title} · mic on" if title else "Mic on"
        self.muted_text = f"{title} · muted" if title else "Mic muted"
        self.muted = False  # the microphone is open, and what it hears is dropped
        self.log = log
        self.shown = False
        self.problem = ""
        self._launch = launch
        self._stopping = stopping
        self._widget = None
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._preparing = False

    def prepare(self) -> None:
        if self._preparing:
            return
        self._preparing = True
        threading.Thread(target=self._prepare, name="indicator", daemon=True).start()

    def _prepare(self) -> None:
        try:
            with self._lock:
                self._start()
        finally:
            self._ready.set()

    def _start(self) -> bool:
        if self._widget is not None and self._widget.alive():
            return True
        self._widget = None
        try:
            self._widget = self._launch(self.log)
        except IndicatorError as exc:
            self.problem = str(exc)
            self.log.warning("indicator: %s", exc)
            return False
        return True

    def show(self) -> bool:
        """Put the pill on screen. False when that could not be confirmed."""
        self.prepare()
        while not self._ready.wait(0.2):
            if self._stopping():
                return False
        with self._lock:
            for _ in range(2):
                if not self._start():
                    break
                word, text = ("muted", self.muted_text) if self.muted else ("on", self.text)
                if self._widget.command(f"{word}\t{text}", word, ACK_TIMEOUT_S):
                    self.shown = True
                    self.problem = ""
                    return True
                self.problem = "it did not come up"
                self.log.warning("indicator: no answer to 'on'; restarting it")
                self._widget.kill()
                self._widget = None
            self.shown = False
            return False

    def hide(self) -> None:
        with self._lock:
            self.shown = False
            widget = self._widget
            if widget is None or not widget.alive():
                return
            if not widget.command("off", "off", 1.0):
                # Never leave a pill up over a closed microphone.
                widget.kill()
                self._widget = None

    # ------------------------------------------------------------------------
    def set_muted(self, muted: bool) -> None:
        """Make the pill, now or when it is next shown, say muted or on."""
        if muted == self.muted:
            return
        self.muted = muted
        if self.shown:
            self.show()

    def ensure(self) -> bool:
        """The microphone is open: is the pill still up? Bring it back if not."""
        widget = self._widget
        if self.shown and widget is not None and widget.alive():
            return True
        if self.shown:
            self.log.warning("indicator: it died while the microphone was open; restarting it")
        return self.show()

    def status(self) -> str:
        """For the state file. Takes no lock: write_state calls it under its own."""
        if self.shown:
            return "shown"
        return f"failed: {self.problem}" if self.problem else "hidden"


class GuardedSource:
    """A microphone that cannot be open without the indicator being told.

    The pill goes up before the device is opened and comes down after it is
    closed, so every path that opens or closes the microphone is covered
    without the capture loop having to remember.
    """

    def __init__(self, inner, indicator: Indicator) -> None:
        self.inner = inner
        self.indicator = indicator

    def __getattr__(self, name: str):
        return getattr(self.inner, name)

    def open(self) -> None:
        if not self.indicator.show() and self.indicator.required:
            raise SourceError(
                "the on-screen microphone indicator cannot be shown "
                f"({self.indicator.problem or 'unknown reason'}) and `indicator` is set to "
                "`require`, so the microphone stays closed"
            )
        try:
            self.inner.open()
        except BaseException:
            self.indicator.hide()
            raise

    def read(self, timeout: float = 0.25):
        return self.inner.read(timeout=timeout)

    def close(self) -> None:
        try:
            self.inner.close()
        finally:
            self.indicator.hide()
