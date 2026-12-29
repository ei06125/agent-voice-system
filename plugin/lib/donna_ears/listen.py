"""The listener: microphone -> utterances -> text -> events on stdout.

It runs as a Claude Code plugin monitor. Claude Code starts it with the
session, turns every burst of stdout lines into a notification that wakes the
model, and stops it when the session ends. Everything here follows from that:

* stdout carries only what the model should read. Diagnostics go to the log.
* The microphone is open exactly as long as this process lives, so the process
  must not outlive its session. Claude Code sends SIGTERM on a normal exit; a
  watchdog covers the case where Claude Code itself is killed.
* Only one listener may hold the microphone. A second session waits its turn
  instead of hearing, and answering, the same words. `ears resume` in a waiting
  session moves the microphone to it (grant.py).
* An utterance that is only the key phrase is not speech for the model: it runs
  the configured command (keyphrase.py) and is neither delivered nor stored.
"""

from __future__ import annotations

import json
import logging
import logging.handlers
import os
import queue
import signal
import subprocess
import threading
import time

from . import audio, config, events, grant, indicator, owner, ownercheck, stt, textfilter, voice
from .batcher import Batcher, Utterance
from .keyphrase import KeyPhrase
from .lock import FileLock
from .mute import MuteSwitch
from .segmenter import FRAME_SAMPLES, SAMPLE_RATE, Segmenter

# Exit status for "do not restart me": the launcher's supervisor loop respawns
# the listener after a crash, but not after a problem only the user can fix.
EXIT_FATAL = 75

ERROR_REPEAT_S = 300.0  # the same complaint at most once per five minutes

# Once asked to stop, the process is gone within this many seconds no matter
# what: an open microphone must never outlive its session because a teardown
# call got stuck.
STOP_DEADLINE_S = 5.0

# Handing the microphone to another session (`ears resume` there).
HANDOVER_DRAIN_S = 4.0  # at most this long for the transcription still in flight
HANDOVER_TARGET_S = 10.0  # for the other listener to queue, before its resume is withdrawn
HANDOVER_SETTLE_S = 2.0  # after letting go of the lock: how long for it to be taken
YIELD_S = 0.1  # a waiter that got a lock meant for another stays away this long
OPEN_BACKOFF_S = 2.0  # the wait after a failed open; raised to the number of failures, 30 s at most
CONTROL_POLL_S = 0.3  # how often capture looks at the grant and at `control.json`

# Speaking and listening at once. While a reply is played through loudspeakers
# the microphone hears it, and voice detection cannot tell it from the user, so
# those frames are ignored, plus a moment for the room to go quiet. Through
# headphones nothing leaks: the microphone stays open, and the user talking
# over the reply stops it.
GATE_HANGOVER_S = 0.4
BARGE_IN_S = 0.3  # this much continuous speech counts as talking over the reply


def make_logger() -> logging.Logger:
    log = logging.getLogger("ears")
    log.setLevel(logging.INFO)
    log.propagate = False
    if not log.handlers:
        handler = logging.handlers.RotatingFileHandler(
            config.log_path(), maxBytes=1_000_000, backupCount=2
        )
        handler.setFormatter(logging.Formatter("%(asctime)s %(process)d %(levelname)s %(message)s"))
        log.addHandler(handler)
    return log


class MicLock(FileLock):
    """Advisory lock that says "this process has the microphone"."""

    def __init__(self) -> None:
        super().__init__(config.lock_path())


class TranscriptLog:
    """Append-only record of everything heard in one session.

    The events are the push; this is the memory. ``ears tail`` and
    ``ears since`` read it back.
    """

    def __init__(self, session_id: str) -> None:
        safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in session_id)
        self.path = config.sessions_dir() / f"{safe or 'session'}.jsonl"

    def append(self, utterance: Utterance, speaker: dict | None = None) -> None:
        record = {
            "t0": round(utterance.started_at, 2),
            "t1": round(utterance.ended_at, 2),
            "lang": utterance.language,
            "text": utterance.text,
        }
        if speaker is not None:
            # Whose voice it was, for shadow-mode review and calibration. The
            # file is private to the user, like the words themselves.
            record["speaker"] = speaker
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")


class Listener:
    def __init__(self, cfg: dict, args, out: events.EventWriter, log: logging.Logger) -> None:
        self.cfg = cfg
        self.args = args
        self.out = out
        self.log = log
        self.stop = threading.Event()
        self._signalled: int | None = None
        self._done = threading.Event()
        self.owner_pid = int(os.environ.get("CLAUDE_PID") or 0) or os.getppid()
        # The app this listener runs in, when it runs in one: it must not outlive it.
        self.app_pid = int(os.environ.get("DONNA_APP_PID") or 0)
        self.session_id = os.environ.get("CLAUDE_CODE_SESSION_ID") or f"manual-{os.getpid()}"
        self.started_at = time.time()
        self.process_start = config.process_start(os.getpid())
        self._start_retry_at = 0.0
        if not self.process_start:
            log.warning(
                "cannot read this process's own start time (%s): until it can, no holder "
                "will hand it the microphone",
                config.PS,
            )
        self._unconfirmed: float | None = None  # a grant it cannot confirm, by created_at
        self.batcher = Batcher(cfg)
        self.transcript = TranscriptLog(self.session_id)
        self.server: stt.WhisperServer | None = None
        self._server_lock = threading.Lock()  # a restart of it excludes handing over
        self._retiring = False
        self.vad = None
        self._stt_queue: queue.Queue = queue.Queue(maxsize=64)
        self._errors: dict[str, float] = {}
        self._state_lock = threading.Lock()
        self._state: dict = {}
        # Set before the source is opened and cleared after it is closed:
        # `ears mic off` takes False to mean that the device is not open.
        self._device_open = False
        self._reopen = threading.Event()
        self._probing = threading.Event()
        self._lock = MicLock()  # replaced by the one a waiting thread acquired
        self._handing_over = False
        self._generation = 0  # moves on each handover: late transcriptions are dropped
        self.utterances = 0
        self.rejected = 0
        self.pushed = 0
        self.dropped_segments = 0
        self.barge_ins = 0
        self.last_voice_wall = 0.0
        # Owned by the capture thread; stamped onto each segment (_stamp), so
        # the transcription worker never reads them.
        self._device = ""
        self._epoch = 0
        self._replying = False
        self._speaker_mode = str(cfg["speaker"])
        # Used only by the transcription worker; loads its model lazily there.
        self.owner = ownercheck.OwnerCheck(cfg, log, self.error_once)
        self.speaker_dropped = 0
        # Used only by the transcription worker.
        self.wake = KeyPhrase(cfg, log, self.error_once, out.notice)
        # The on-screen pill; made in _serve, and only for a real microphone.
        self.indicator: indicator.Indicator | None = None
        # The mute press. Muted, the microphone is open and its audio dropped.
        self.mute = MuteSwitch(bool(cfg["mute_gesture"]), log)
        self.muted = False
        self._muted_at = 0.0

    # ------------------------------------------------------------------ state

    def write_state(self, status: str | None = None, **extra) -> bool:
        """Publish what this listener is doing. False when it could not be written."""
        with self._state_lock:
            if status:
                self._state["status"] = status
                self._state.pop("detail", None)
            self._state.update(extra)
            self._state.update(
                pid=os.getpid(),
                protocol=grant.PROTOCOL,
                process_start=self.process_start,
                unconfirmed=self._unconfirmed,
                claude_pid=self.owner_pid,
                app_pid=self.app_pid,
                session_id=self.session_id,
                started_at=self.started_at,
                updated_at=time.time(),
                mode=self.batcher.mode,
                model=str(self.cfg["model"]),
                language=str(self.cfg["language"]),
                utterances=self.utterances,
                rejected=self.rejected,
                wake=self.wake.count,
                pushed=self.pushed,
                pending=len(self.batcher),
                dropped_segments=self.dropped_segments,
                speaker_mode=self._speaker_mode,
                speaker=dict(self.owner.counts, dropped=self.speaker_dropped),
                last_voice_at=self.last_voice_wall,
                whisper_pid=self.server.pid if self.server else 0,
                muted=self.muted,
                device_open=self._device_open,
                indicator=self.indicator.status() if self.indicator else "off",
            )
            try:
                config.write_json_atomic(config.state_path(os.getpid()), self._state)
            except OSError as exc:
                self.log.warning("could not write state: %s", exc)
                return False
            return True

    def error_once(self, key: str, message: str) -> None:
        """Tell the model about a problem, without repeating it every second."""
        if self._stopping():
            return  # things break while a session is torn down; that is not news
        now = time.monotonic()
        if now - self._errors.get(key, float("-inf")) < ERROR_REPEAT_S:
            return
        self._errors[key] = now
        self.log.error("%s: %s", key, message)
        self.out.error(message)

    # --------------------------------------------------------------- lifetime

    def _stopping(self) -> bool:
        return self._signalled is not None or self.stop.is_set()

    def _on_signal(self, signum, frame) -> None:  # noqa: ARG002
        # Runs in the main thread, and re-enters itself when signals arrive
        # together. At the end of a session they do: Claude Code signals the
        # process group, the launcher forwards that, and the SessionEnd hook
        # adds its own, all within a millisecond. So this must not take a lock.
        # Event.set() takes one, and a nested call would then wait forever for
        # the lock its own outer call is holding, with the microphone open.
        # Record the signal and nothing else; the wake-up pipe installed in
        # run() hands it to a thread that is free to do the rest.
        self._signalled = signum

    def _relay_signals(self, fd: int) -> None:
        while True:
            try:
                data = os.read(fd, 32)
            except OSError:
                return
            if not data:
                return
            self.log.info("signal %s: stopping", data[-1])
            self.stop.set()

    def _watchdog(self) -> None:
        """Stop when the session that owns us is gone, even if nobody told us,
        and make sure that stopping actually ends the process."""
        while not self.stop.wait(1.0):
            if self._signalled is not None:
                self.stop.set()
            elif not config.pid_alive(self.owner_pid):
                self.log.info("owner pid %s is gone: stopping", self.owner_pid)
                self.stop.set()
            elif self.app_pid and not config.pid_alive(self.app_pid):
                self.log.info("app pid %s is gone: stopping", self.app_pid)
                self.stop.set()
            elif self.out.broken:
                self.log.info("stdout closed: stopping")
                self.stop.set()
        if not self._done.wait(STOP_DEADLINE_S):
            self.log.error("shutdown exceeded %ss: exiting forcibly", STOP_DEADLINE_S)
            try:
                if self.server:
                    self.server.kill()
            finally:
                os._exit(0)

    def run(self) -> int:
        read_fd, write_fd = os.pipe()
        os.set_blocking(write_fd, False)
        signal.set_wakeup_fd(write_fd, warn_on_full_buffer=False)
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(signum, self._on_signal)
        threading.Thread(
            target=self._relay_signals, args=(read_fd,), name="signals", daemon=True
        ).start()
        threading.Thread(target=self._watchdog, name="watchdog", daemon=True).start()
        config.listeners()  # clears out whatever a killed listener left behind
        self.log.info(
            "listener start session=%s owner=%s source=%s",
            self.session_id,
            self.owner_pid,
            self.args.input_file or "microphone",
        )
        try:
            if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED", "1").lower() in ("0", "false"):
                # Nobody is sitting at this session; it has no business listening.
                self.write_state("standby", detail=grant.UNATTENDED)
                self.stop.wait()
                return 0
            granted: bool | None = None
            while True:
                if granted is None:
                    granted = self._wait_for_microphone()
                if granted is None or self._stopping():
                    return 0
                code = self._serve(granted)
                if code is not None:
                    return code
                granted = self._let_go()
        except Exception:  # noqa: BLE001
            self.log.exception("listener crashed")
            return 1
        finally:
            if self.server:
                self.server.stop()
            self._lock.release()
            try:
                grant.cancel(os.getpid())
                config.state_path(os.getpid()).unlink()
            except OSError:
                pass
            self.log.info(
                "listener stop utterances=%s pushed=%s rejected=%s wake=%s",
                self.utterances,
                self.pushed,
                self.rejected,
                self.wake.count,
            )
            self._done.set()

    # ------------------------------------------------------------- the queue

    def _learn_start(self) -> None:
        """A listener that could not read its own start time cannot be handed
        the microphone: while it waits, it tries again."""
        if self.process_start or time.monotonic() < self._start_retry_at:
            return
        self._start_retry_at = time.monotonic() + grant.LOOKUP_RETRY_S
        self.process_start = config.process_start(os.getpid())
        if self.process_start:
            self.log.info("read this process's own start time")
            if "status" in self._state:
                self.write_state()

    def _note_grant(self, verdict: str) -> bool:
        """Record whether the grant that stands names a listener this one cannot
        confirm; `ears resume` and `ears status` read it in the state. True when
        that changed."""
        created = grant.read().get("created_at") if verdict == "unverified" else None
        if created == self._unconfirmed:
            return False
        self._unconfirmed = created
        if created:
            self.log.warning(
                "grant: cannot confirm the listener `ears resume` named: "
                "the microphone does not move to it"
            )
        return True

    def _sit_out(self) -> None:
        """Wait, holding the lock, until looking again can tell more. A grant
        that goes, or that now names this listener, ends the wait."""
        until = time.monotonic() + grant.LOOKUP_RETRY_S
        while (
            time.monotonic() < until
            and grant.awaiting_another(os.getpid(), self.session_id)
            and not self.stop.wait(0.1)
            and not self._stopping()
        ):
            self._learn_start()

    def _wait_for_microphone(self) -> bool | None:
        """Wait until ``mic.lock`` is this listener's to use.

        True when `ears resume` named this listener, False when the microphone
        simply came free, None when asked to stop first.
        """
        announced = deferred = False
        lock: MicLock | None = None  # taken, and not this listener's to use yet
        try:
            while not self._stopping():
                self._learn_start()
                if lock is None:
                    lock = MicLock()
                    if not lock.try_acquire():
                        if not announced:
                            announced = True
                            self.log.info("standby: another session holds the microphone")
                        # `queued`: about to block, so a holder handing over to
                        # this listener may let go.
                        with self._state_lock:
                            self._state.pop("device", None)
                        self._unconfirmed = None  # about to block, no longer looking
                        self.write_state(
                            "standby", detail="another session holds the microphone", queued=True
                        )
                        if not self._block_on(lock):
                            return None
                verdict = grant.take(
                    os.getpid(), self.session_id, self.log, leaving=self._stopping, waiting=True
                )
                if verdict == "leaving":
                    return None
                self._note_grant(verdict)
                if verdict not in ("other", "unverified"):
                    self._lock, lock = lock, None
                    with self._state_lock:
                        self._state["queued"] = False
                    return verdict == "mine"
                if verdict == "other":
                    lock.release()
                    lock = None
                if not deferred:
                    deferred = True
                    self.log.info("standby: the microphone is for another session")
                # Not confirmed: the lock stays here, the device unopened. Free,
                # it would go to a donna 1.1.0 listener, which ignores grants.
                detail = "another session holds the microphone" if lock is None else grant.KEEPING
                self.write_state("standby", detail=detail, queued=False)
                if lock is None:
                    self.stop.wait(YIELD_S)
                else:
                    self._sit_out()
            return None
        finally:
            if lock is not None:
                lock.release()

    def _block_on(self, lock: MicLock) -> bool:
        """Block on the lock, on a thread, so that a stop is still obeyed. A
        thread left blocked dies with the process, and its lock with it."""
        acquired = threading.Event()
        failed: list[OSError] = []

        def acquire() -> None:
            try:
                lock.acquire()
            except OSError as exc:
                failed.append(exc)
            acquired.set()

        threading.Thread(target=acquire, name="mic-queue", daemon=True).start()
        while not acquired.wait(0.2):
            if self._stopping():
                return False
            self._learn_start()
        if failed:
            raise failed[0]
        if self._stopping():
            lock.release()
            return False
        return True

    def _let_go(self) -> bool | None:
        """Release the microphone lock to the listener `ears resume` named,
        once it is waiting for it. The device is already closed.

        None when released, or when this listener is ending. Otherwise the lock
        is kept and this listener serves again: True when `ears resume` has
        since run here, False when the grant has gone (its listener died or did
        not queue in time, or `ears pause` withdrew it) and ``control.json``
        says whether to listen.
        """
        waiting_for: dict = {}
        deadline = 0.0

        def overdue(granted: dict) -> bool:
            nonlocal waiting_for, deadline
            if granted != waiting_for:  # a newer resume gets the whole time
                waiting_for, deadline = granted, time.monotonic() + HANDOVER_TARGET_S
                self.log.info(
                    "handover: waiting for pid %s to queue for the microphone", granted["pid"]
                )
            return time.monotonic() >= deadline

        while True:
            verdict = grant.let_go(
                os.getpid(),
                self.session_id,
                self._lock.release,
                leaving=self._stopping,
                overdue=overdue,
                log=self.log,
            )
            if verdict not in ("wait", "unverified"):
                break
            if self._note_grant(verdict):
                self.write_state()
            if self.stop.wait(0.05) or self._stopping():
                return None
        if verdict == "leaving":
            return None
        self._note_grant(verdict)  # published by the next state written
        if verdict == "mine":
            return True
        if verdict == "expired":
            self.log.warning(
                "handover: pid %s did not queue, or could not be checked, within %.0f s: "
                "resume withdrawn, the microphone stays here",
                waiting_for["pid"],
                HANDOVER_TARGET_S,
            )
            return False
        if verdict == "none":
            self.log.info("handover: called off, the microphone stays here")
            return False
        self.log.info("handover: released the microphone")
        # Only now: a handover that is called off serves again, still muted.
        self._unmute()
        self.write_state("standby", detail="another session holds the microphone", queued=False)

        # Do not queue up again before it has been taken, unless it is already
        # on its way back here.
        deadline = time.monotonic() + HANDOVER_SETTLE_S
        while (
            time.monotonic() < deadline
            and grant.awaiting_another(os.getpid(), self.session_id)
            and not self.stop.wait(0.02)
        ):
            pass
        return None

    def _fatal(self, message: str) -> int:
        if self._stopping():
            # The speech server and the download share our process group, so a
            # session ending mid-start takes them down first. Not an error.
            return 0
        self.log.error("fatal: %s", message)
        self.out.error(message)
        self.write_state("error", detail=message)
        return EXIT_FATAL

    def _serve(self, granted: bool = False) -> int | None:
        """Hold the microphone. The exit status, or None once it is handed over."""
        # Every session starts out in its configured mode, whatever the last
        # one left behind. A listener that is restarted within a session keeps
        # what the user chose in it. Paused stays paused whoever takes over:
        # only `ears resume` (a grant, taken before this) opens it again.
        grant.start_session(
            self.session_id,
            mode=str(self.cfg["mode"]),
            speak=bool(self.cfg["speak"]),
            speaker=str(self.cfg["speaker"]),
        )
        if granted:
            self._unmute()  # `ears resume` always means: hear me
            self.log.info("grant: `ears resume` gave this session the microphone")
        self._handing_over = False
        self._reopen.clear()
        self.write_state("starting")

        if (
            self.indicator is None
            and not self.args.input_file
            and indicator.mode(self.cfg) != "off"
        ):
            # Started now, hidden, so that building it the first time overlaps
            # the speech model loading. It is shown when the microphone opens.
            self.indicator = indicator.Indicator(self.cfg, self.log, stopping=self._stopping)
            self.indicator.prepare()

        if not stt.model_path(self.cfg).exists():
            if not stt.model_is_named(self.cfg):
                return self._fatal(f"speech model not found: {stt.model_path(self.cfg)}")
            self.out.notice(
                f"downloading the speech model '{self.cfg['model']}' (first run only); "
                "listening starts when it finishes"
            )
            self.write_state("starting", detail="downloading speech model")
            try:
                stt.download_model(self.cfg)
            except (stt.SttError, subprocess.SubprocessError, OSError) as exc:
                return self._fatal(f"could not download the speech model: {exc}")

        self._retiring = False
        self.server = stt.WhisperServer(self.cfg, self.log)
        try:
            self.server.start()
        except stt.SttError as exc:
            return self._fatal(str(exc))

        from silero_vad_notorch import load_silero_vad

        self.vad = self.vad or load_silero_vad()
        self._stt_queue = queue.Queue(maxsize=64)
        threading.Thread(
            target=self._stt_worker, args=(self.server, self._stt_queue), name="stt", daemon=True
        ).start()

        if self.args.input_file:
            source = audio.FileSource(
                self.args.input_file,
                realtime=not self.args.fast,
                hold_open=not self.args.exit_at_eof,
            )
        else:
            source = audio.MicSource(str(self.cfg["device"]))
            if self.indicator:
                source = indicator.GuardedSource(source, self.indicator)
        try:
            code = self._capture(source)
        finally:
            self._close(source)
        if not self._handing_over:
            return code
        self.write_state("standby", detail="handing the microphone over")
        self._retire()
        return None

    def _retire(self) -> None:
        """Stop serving, the source already closed: finish what was heard,
        deliver it and stop the speech server."""
        self._retiring = True  # no restart of the speech server from here on
        segments = self._stt_queue
        deadline = time.monotonic() + HANDOVER_DRAIN_S
        while segments.unfinished_tasks and time.monotonic() < deadline:
            if self.stop.wait(0.05):
                break
        self._generation += 1
        late = segments.unfinished_tasks
        if late:
            self.dropped_segments += late
            self.log.warning("handover: %s segment(s) not transcribed in time: dropped", late)
        while True:
            try:
                segments.get_nowait()
            except queue.Empty:
                break
            segments.task_done()
        segments.put(None)  # ends the worker
        self._flush()
        # A restart begun before this is ended, not waited out: a start-up can
        # take minutes, and the next holder must not meet a second server.
        while not self._server_lock.acquire(timeout=0.1):
            if self.server:
                self.server.kill()
        try:
            server, self.server = self.server, None
        finally:
            self._server_lock.release()
        if server:
            server.stop()

    # ---------------------------------------------------------------- capture

    def _capture(self, source) -> int:
        cfg = self.cfg
        threshold = float(cfg["vad_threshold"])
        segmenter = Segmenter(
            threshold=threshold,
            min_silence_ms=float(cfg["min_silence_ms"]),
            pre_roll_ms=float(cfg["pre_roll_ms"]),
            min_speech_ms=float(cfg["min_speech_ms"]),
            max_utterance_s=float(cfg["max_utterance_s"]),
        )
        paused = False
        opened = False
        unconfirmed = kept = False  # a grant for another listener that cannot be confirmed
        failures = 0
        retry_at = 0.0
        ended = False
        now = time.monotonic()
        last_voice = now
        last_frame = now
        next_control = 0.0
        next_state = 0.0
        next_probe = now + 15.0
        silent_since: float | None = None
        warned_silent = False
        speaking = voice.SpeakingWatch()
        barge_in = bool(cfg["voice_barge_in"])
        barge_frames = max(1, round(BARGE_IN_S * SAMPLE_RATE / FRAME_SAMPLES))
        gate_until = 0.0
        gated = False
        voiced_run = 0
        barged = False

        while not self._stopping():
            now = time.monotonic()

            if now >= next_control:
                next_control = now + CONTROL_POLL_S
                # Looked at and used up in one step: a later pause or resume
                # must not be undone.
                verdict = grant.take(os.getpid(), self.session_id, self.log, leaving=self._stopping)
                unconfirmed = verdict == "unverified"
                if self._note_grant(verdict):
                    self.write_state()
                if verdict == "other":
                    self.log.info("handover: `ears resume` ran in another session")
                    self._submit(segmenter.flush(time.time()))
                    self._handing_over = True
                    break
                if self.muted and (verdict == "mine" or config.unmute_asked_at() >= self._muted_at):
                    self._unmute()
                    segmenter.reset()
                    self.vad.reset_states()
                control = config.read_control()
                self._apply_control(control)
                if control["paused"] != paused:
                    paused = control["paused"]
                    self.log.info("paused -> %s", paused)
                    retry_at = 0.0
                    if paused:
                        self._submit(segmenter.flush(time.time()))
                        self._close(source)
                        opened = False
                        self._unmute()  # closed now; opening it again is asked for
                        kept = False  # the state now says paused, not kept
                        self.write_state("paused")

            if now >= next_state:
                next_state = now + 2.0
                if opened and not paused:
                    self._check_indicator()
                self.write_state()

            if paused:
                # The microphone is closed. Still deliver what was heard before.
                self._tick(False, now - last_voice)
                self.stop.wait(0.2)
                continue

            if self._reopen.is_set():
                self._reopen.clear()
                self._submit(segmenter.flush(time.time()))
                self._close(source)
                opened = False
                next_control = 0.0  # look at the grant again before opening
                continue

            if not opened:
                if now < retry_at:
                    # Not one long sleep: pause and `ears resume` elsewhere
                    # must still be seen.
                    self._tick(False, now - last_voice)
                    self.stop.wait(0.2)
                    continue
                if retry_at:
                    # A retry is due: look at the grant again before it.
                    retry_at = 0.0
                    next_control = 0.0
                    continue
                if unconfirmed:
                    # Nothing new opens while the microphone may be for someone
                    # else; a stream that is running goes on. This one is not:
                    # the lock stays here, the device closed.
                    if not kept:
                        kept = True
                        self.log.info("capture: the grant cannot be confirmed: not opening")
                        self.write_state("standby", detail=grant.KEEPING, queued=False)
                    self._tick(False, now - last_voice)
                    self.stop.wait(0.2)
                    continue
                if kept:
                    kept = False
                    self.write_state("starting")
                try:
                    # Say "opening", then look at the switch: `ears mic off`
                    # sets the switch and then reads the state, so one of the
                    # two sees the other.
                    self._device_open = True
                    if not self.write_state():
                        raise audio.SourceError("cannot write the listener state")
                    if config.read_control()["paused"]:
                        self._device_open = False
                        next_control = 0.0
                        continue
                    # The last thing before the open, after every write and log
                    # above: a stop that arrived meanwhile must not open the device.
                    if self._stopping():
                        break
                    source.open()
                except audio.SourceError as exc:
                    self._device_open = False
                    failures += 1
                    self.write_state("error", detail=str(exc))
                    self.log.warning("open failed (%s): %s", failures, exc)
                    if failures >= 3:
                        self.error_once("open", f"cannot open the microphone: {exc}")
                    retry_at = time.monotonic() + min(30.0, OPEN_BACKOFF_S**failures)
                    continue
                failures = 0
                if config.read_control()["paused"]:  # switched off during the open
                    self._close(source)
                    next_control = 0.0
                    continue
                opened = True
                self._on_open(source.name)
                if source.is_microphone:
                    self.mute.start()
                segmenter.reset()
                self.vad.reset_states()
                last_frame = time.monotonic()
                self.log.info("listening on %s", source.name)
                self.write_state("listening", device=source.name)
                self._report_indicator()

            try:
                frame = source.read(timeout=0.25)
            except audio.EndOfSource:
                ended = True
                break
            now = time.monotonic()

            if frame is None:
                if now - last_frame > 3.0:
                    self.log.warning("no audio for 3 s: reopening %s", source.name)
                    self._close(source)
                    opened = False
                    next_control = 0.0  # look at the grant again before opening
                self._tick(segmenter.in_speech, now - last_voice)
                continue
            last_frame = now

            if source.is_microphone:
                wanted = self.mute.poll()
                if wanted and not self.muted:
                    self._submit(segmenter.flush(time.time()))  # said before the press
                    self._mute()
                elif self.muted and not wanted:
                    self._unmute()
                    segmenter.reset()
                    self.vad.reset_states()
                if self.muted:
                    silent_since = None
                    self._tick(False, now - last_voice)
                    next_probe = self._probe_if_due(source, next_probe, now)
                    continue

            if source.is_microphone and not warned_silent:
                if float(abs(frame).max()) == 0.0:
                    silent_since = silent_since or now
                    if now - silent_since > 6.0:
                        warned_silent = True
                        app = (
                            "DraftEARs"
                            if self.app_pid
                            else os.environ.get("TERM_PROGRAM") or "your terminal app"
                        )
                        self.error_once(
                            "silent",
                            f"the microphone ({source.name}) is delivering pure digital silence. "
                            "On macOS that usually means the app has no microphone "
                            "permission: System Settings > Privacy & Security > Microphone, "
                            f"enable {app}, then restart the session.",
                        )
                else:
                    silent_since = None

            reply = speaking.get()
            self._on_reply(bool(reply))
            if reply and reply.get("gate"):
                gate_until = now + GATE_HANGOVER_S
            if now < gate_until:
                if not gated:
                    gated = True
                    # Keep what the user had said so far; the reply has not
                    # reached the microphone yet.
                    self._submit(segmenter.flush(time.time()))
                    self.log.info("gate on: a reply is playing through loudspeakers")
                self._tick(False, now - last_voice)
                continue
            if gated:
                gated = False
                self.vad.reset_states()
                self.log.info("gate off")

            probability = float(self.vad(frame, SAMPLE_RATE).reshape(-1)[0])
            if probability >= threshold:
                last_voice = now
                self.last_voice_wall = time.time()
            if reply and barge_in:
                voiced_run = voiced_run + 1 if probability >= threshold else 0
                if voiced_run >= barge_frames and not barged:
                    barged = voice.interrupt()
                    if barged:
                        self.barge_ins += 1
                        self.log.info("barge-in: the user spoke over the reply")
            else:
                voiced_run = 0
                barged = False
            self._submit(segmenter.push(frame, probability, time.time()))
            self._tick(segmenter.in_speech, now - last_voice)

            if not segmenter.in_speech:
                next_probe = self._probe_if_due(source, next_probe, now)

        if ended:
            # A file source ran out: transcribe and deliver what is left, then go.
            self._submit(segmenter.flush(time.time()))
            self._stt_queue.join()
            self._flush()
        return 0

    # ------------------------------------------------------------------------
    def _close(self, source) -> None:
        source.close()
        self._device_open = False

    # ------------------------------------------------------------------------
    def _probe_if_due(self, source, due: float, now: float) -> float:
        """Look for a new default input now and then. Returns when to look next."""
        if not source.follows_default or now < due:
            return due
        if not self._probing.is_set():
            self._probing.set()
            threading.Thread(target=self._probe_default, args=(source.name,), daemon=True).start()
        return now + 15.0

    # ------------------------------------------------------------------------
    def _mute(self) -> None:
        """Drop what the microphone hears from here on, then say so on screen."""
        self.muted = True
        self._muted_at = time.time()
        self._epoch += 1
        self.log.info("muted by the headphones")
        if self.indicator:
            self.indicator.set_muted(True)
        self.write_state()

    # ------------------------------------------------------------------------
    def _unmute(self) -> None:
        """Undo a mute, whoever asked. The pill changes before anything is heard."""
        if not self.muted:
            return
        self.mute.clear()
        if self.indicator:
            self.indicator.set_muted(False)
        self.muted = False
        self._epoch += 1
        self.log.info("unmuted")
        self.write_state()

    def _probe_default(self, current: str) -> None:
        try:
            name = audio.probe_default_input()
            if name and name != current:
                self.log.info("default input changed: %r -> %r", current, name)
                self._reopen.set()
        finally:
            self._probing.clear()

    # ------------------------------------------------------------ transcription

    def _apply_control(self, control: dict) -> None:
        """Runtime switches the capture thread applies (pause is handled there)."""
        changed = False
        if control["mode"] and control["mode"] != self.batcher.mode:
            self.log.info("mode -> %s", control["mode"])
            self.batcher.mode = control["mode"]
            changed = True
        if control.get("speaker") and control["speaker"] != self._speaker_mode:
            self.log.info("speaker -> %s", control["speaker"])
            self._speaker_mode = control["speaker"]
            changed = True
        if changed:
            self.write_state()

    def _check_indicator(self) -> None:
        """The microphone is open: the pill must be up. Called every 2 s."""
        shown_by = self.indicator
        if shown_by is None or self._stopping() or shown_by.ensure():
            return
        if shown_by.required:
            # Close the microphone; reopening fails until the pill can be shown.
            self._reopen.set()
        self._report_indicator()

    def _report_indicator(self) -> None:
        shown_by = self.indicator
        if shown_by is None or shown_by.shown:
            return
        consequence = (
            "the microphone is being closed until it can be"
            if shown_by.required
            else "the microphone is OPEN WITHOUT IT. `ears pause` closes the microphone; "
            "setting `indicator` to `require` keeps it closed whenever the indicator is missing"
        )
        self.error_once(
            "indicator",
            "the on-screen microphone indicator cannot be shown "
            f"({shown_by.problem or 'unknown reason'}); {consequence}.",
        )

    def _on_open(self, device: str) -> None:
        """Capture (re)opened: a new device, perhaps, and a new epoch."""
        self._device = device
        self._epoch += 1

    def _on_reply(self, replying: bool) -> None:
        """Speech either side of a spoken reply is not one conversation turn."""
        if replying != self._replying:
            self._replying = replying
            self._epoch += 1

    def _stamp(self, segment) -> None:
        segment.device = self._device
        segment.epoch = self._epoch
        segment.speaker_mode = self._speaker_mode

    def _submit(self, segment) -> None:
        if segment is None:
            return
        self._stamp(segment)
        try:
            self._stt_queue.put_nowait(segment)
        except queue.Full:
            self.dropped_segments += 1
            self.log.warning("transcription backlog full: dropped %.1fs", segment.duration)

    def _transcribe(self, samples) -> tuple[str, str]:
        server = self.server
        if server is None:
            return "", ""  # handed over

        def over() -> bool:
            """Done with this server: no restart of it, and nothing to report."""
            return self._stopping() or self._retiring or self.server is not server

        try:
            return server.transcribe(samples)
        except stt.SttError as exc:
            if over():
                return "", ""
            self.log.warning("transcription failed, restarting whisper-server: %s", exc)
        try:
            with self._server_lock:
                if over():
                    return "", ""
                server.stop()
                if over():
                    return "", ""
                server.start()
            return server.transcribe(samples)
        except stt.SttError as exc:
            if not over():
                self.error_once("stt", f"speech recognition is failing: {exc}")
            return "", ""

    def _stt_worker(self, server, segments: queue.Queue) -> None:
        """One per time this listener serves; ``None`` in the queue ends it."""
        if server is not None:
            try:
                started = time.monotonic()
                server.warm_up()
                self.log.info("model warm in %.1fs", time.monotonic() - started)
            except stt.SttError as exc:
                self.log.warning("warm-up failed: %s", exc)
        while True:
            segment = segments.get()
            try:
                if segment is None:
                    return
                self._handle(segment)
            except Exception:  # noqa: BLE001 - one bad clip must not end the session
                self.log.exception("transcription worker error")
            finally:
                segments.task_done()

    def _handle(self, segment) -> None:
        """One segment: whose voice (if checked), then words, then delivery."""
        import numpy as np

        generation = self._generation
        samples = np.concatenate(segment.frames)
        try:
            check = self.owner.assess(segment, samples)
        except Exception:  # noqa: BLE001 - the check must never cost a segment
            self.log.exception("speaker check error")
            check = None
        if check is not None and check.route == owner.DROP:
            # Not the owner: never transcribed, so the words never exist.
            self.speaker_dropped += 1
            self.log.info(
                "segment %.1fs (voiced %.1fs) dropped: %s (%s)",
                segment.duration,
                segment.voiced_seconds,
                check.decision.kind,
                check.decision.reason,
            )
            return
        started = time.monotonic()
        raw, language = self._transcribe(samples)
        if generation != self._generation:
            return  # the microphone moved on while this was being transcribed
        text = textfilter.accept(raw) if raw else None
        self.log.info(
            "utterance %.1fs (voiced %.1fs) transcribed in %.1fs: %s",
            segment.duration,
            segment.voiced_seconds,
            time.monotonic() - started,
            f"{len(text)} chars [{language}]" if text else "rejected",
        )
        if not text:
            self.rejected += 1
            return
        if self.wake.matches(text):
            # Before the transcript and the batch: these words are a command to
            # this machine, not something to keep or to tell the model.
            self.wake.trigger()
            return
        utterance = Utterance(
            text=text,
            started_at=segment.started_at,
            ended_at=segment.ended_at,
            language=language,
            unverified=check is not None and check.route == owner.UNVERIFIED,
        )
        self.transcript.append(utterance, check.record() if check else None)
        self.batcher.add(utterance)
        self.utterances += 1

    # ---------------------------------------------------------------- delivery

    def _tick(self, speech_active: bool, quiet_for: float) -> None:
        stt_busy = self._stt_queue.unfinished_tasks > 0
        if self.batcher.due(speech_active, stt_busy, quiet_for):
            self._flush()

    def _flush(self) -> None:
        items = self.batcher.take()
        if not items:
            return
        for block in events.render(items):
            if not self.out.emit(block):
                self.stop.set()
                return
        self.pushed += 1
        self.log.info("pushed %s utterance(s) as event %s", len(items), self.pushed)
        self.write_state()


def main(args) -> int:
    config.ensure_dirs()
    cfg = config.load()
    log = make_logger()
    out = events.EventWriter(events.claim_stdout(log))
    code = Listener(cfg, args, out, log).run()
    # Leave without running interpreter finalisers. Everything worth keeping is
    # already on disk, and an audio library's exit handler that hangs would
    # keep this process, and the microphone indicator, alive.
    logging.shutdown()
    os._exit(code)
