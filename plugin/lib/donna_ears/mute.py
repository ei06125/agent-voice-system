"""The mute press on AirPods and some Beats headphones (macOS 14 and later).

A press of the stem reaches the process that records, through
``AVAudioApplication``, and only while it records. So a mute leaves the
microphone open: macOS says what the user wants, and the listener drops the
audio. `ears pause` is what closes the microphone.

The listener does without it when PyObjC or the API is missing.
"""

# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
# Dependencies
# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡

from __future__ import annotations

import sys

# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡
# Implementation
# ≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡≡


class MuteSwitch:
    """What the user last asked for with the mute press. For the capture
    thread, which must be the main thread: its run loop may carry the press."""

    # ------------------------------------------------------------------------
    def __init__(self, enabled: bool, log) -> None:
        """``enabled``: the ``mute_gesture`` setting. Nothing is loaded yet."""
        self._enabled = enabled and sys.platform == "darwin"
        self._log = log
        self._application = None
        self._run_loop = None
        self._observer = None
        self._muted = False

    # ------------------------------------------------------------------------
    def start(self) -> None:
        """Ask macOS for the press. Call with the microphone open; repeating it is harmless."""
        if not self._enabled or self._application is not None:
            return
        try:
            from AVFAudio import (
                AVAudioApplication,
                AVAudioApplicationInputMuteStateChangeNotification,
            )
            from Foundation import (
                NSDate,
                NSDefaultRunLoopMode,
                NSNotificationCenter,
                NSRunLoop,
            )

            application = AVAudioApplication.sharedInstance()
            if not application.setInputMuteStateChangeHandler_error_(self._changed, None):
                raise RuntimeError("macOS refused the handler")
            # macOS turns the press down ("not opted in") unless the process
            # observes this too, though the handler already says everything.
            center = NSNotificationCenter.defaultCenter()
            self._observer = center.addObserverForName_object_queue_usingBlock_(
                AVAudioApplicationInputMuteStateChangeNotification, None, None, lambda _note: None
            )
            past = NSDate.distantPast()
            self._run_loop = lambda: NSRunLoop.currentRunLoop().runMode_beforeDate_(
                NSDefaultRunLoopMode, past
            )
            self._application = application
            self._log.info("mute press: available")
        except Exception as exc:  # noqa: BLE001 - listening matters more than the press
            self._enabled = False
            self._log.warning("mute press: not available (%s: %s)", type(exc).__name__, exc)

    # ------------------------------------------------------------------------
    def _changed(self, muted) -> bool:
        """macOS calls this on every change, maybe on another thread: only note it."""
        self._muted = bool(muted)
        return True

    # ------------------------------------------------------------------------
    def poll(self) -> bool:
        """Let a waiting press in. Returns whether the user wants to be muted."""
        if self._run_loop is not None:
            self._run_loop()
        return self._muted

    # ------------------------------------------------------------------------
    def clear(self) -> None:
        """Unmute, and tell macOS, so that the next press mutes again."""
        if self._application is not None:
            self._application.setInputMuted_error_(False, None)
        self._muted = False
