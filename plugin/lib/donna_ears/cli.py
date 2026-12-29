"""Command line for donna ears.

``listen`` and ``doctor`` need the audio dependencies and run under uv. Every
other command is standard library only, because the session hooks call them
and have to return in well under a second.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, config, grant

# What the model is told at the start of every session. A notification from a
# monitor is, to the model, anonymous background output: this text is what
# makes it the user's voice. It is prose for a model, so it lives in its own
# file rather than in a Python string.
PROTOCOL_FILE = Path(__file__).with_name("protocol.md")

STANDBY_NOTE = (
    "\nRight now another Claude Code session holds the microphone, so this session hears "
    "nothing. `ears resume` in this session takes the microphone away from that session. "
    "Run it only when the user asks. Otherwise this session takes over if that one ends. "
    "`ears status` shows who has it.\n"
)

STANDBY_PAUSED_NOTE = (
    "\nRight now another Claude Code session holds the microphone, and it is paused. This "
    "session is on the waiting list: it hears nothing, and the microphone stays closed until "
    "`ears resume` is run, even if that session ends and this one takes over. `ears resume` in "
    "this session also takes the microphone away from that session. Run it only when the user "
    "asks. `ears status` shows who has it.\n"
)

KEPT_NOTE = (
    "\nRight now no session is listening: the microphone is kept closed because the session "
    "`ears resume` named cannot be confirmed. `ears status` shows it, `ears pause` withdraws "
    "that request, and `ears stop` in the session keeping the microphone lets it go. Run any "
    "of these, or `ears resume`, only when the user asks.\n"
)

PAUSED_NOTE = (
    "\nRight now the microphone is paused, so nothing is heard until `ears resume` is run. "
    "Run it only when the user asks.\n"
)

HANDOVER_WAIT_S = 5.0  # how long `ears resume` waits for the microphone to arrive


def protocol() -> str:
    return PROTOCOL_FILE.read_text(encoding="utf-8")


# ----------------------------------------------------------------- helpers


def _ancestors(limit: int = 8) -> list[int]:
    """Process ids above this one, nearest first."""
    found: list[int] = []
    pid = os.getppid()
    for _ in range(limit):
        if pid <= 1:
            break
        found.append(pid)
        try:
            out = subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout.strip()
            pid = int(out)
        except (OSError, ValueError, subprocess.SubprocessError):
            break
    return found


def _own(listeners: list[dict]) -> list[dict]:
    """The listeners of the Claude Code session running this command."""
    claude_pid = os.environ.get("CLAUDE_PID", "")
    if claude_pid.isdigit():
        found = [item for item in listeners if int(item.get("claude_pid") or 0) == int(claude_pid)]
        if found:
            return found
    if listeners:
        above = set(_ancestors())
        found = [item for item in listeners if int(item.get("claude_pid") or 0) in above]
        if found:
            return found
    session = os.environ.get("CLAUDE_CODE_SESSION_ID")
    return [item for item in listeners if session and item.get("session_id") == session]


def _mine(listeners: list[dict]) -> dict | None:
    """This session's listener: the one with the microphone, if it has several."""
    own = _own(listeners)
    return _active(own) or (own[0] if own else None)


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"


def _unconfirmed(granted: dict, listeners: list[dict]) -> bool:
    """Whether a listener reports that it cannot confirm the one the grant names."""
    created = granted.get("created_at")
    return created is not None and any(item.get("unconfirmed") == created for item in listeners)


def _describe(listener: dict, listeners: list[dict]) -> str:
    now = time.time()
    status = listener.get("status", "unknown")
    detail = listener.get("detail", "")
    head = "ears: " + ("waiting" if status == "standby" else status)
    if status == "listening":
        head += f' ({listener.get("mode", "live")}) on "{listener.get("device", "?")}"'
        if listener.get("muted"):
            head += " - MUTED with the AirPods; press again, or run `ears mic on`"
    elif status == "paused":
        head += " - microphone closed; `ears resume` reopens it"
    if detail:
        head += f" - {detail}"
    if status == "standby":
        granted = grant.read()
        if grant.names(granted, listener.get("pid"), listener.get("session_id")):
            if _unconfirmed(granted, listeners):
                head += (
                    " - resume requested, but the move cannot be confirmed yet "
                    "(a `/bin/ps` lookup is failing)"
                )
            else:
                head += " - first in line: resume requested"
    last_voice = float(listener.get("last_voice_at") or 0)
    lines = [
        head,
        "      {utterances} utterances heard, {pushed} events pushed, {pending} pending; "
        "last voice {voice}; up {up}".format(
            utterances=listener.get("utterances", 0),
            pushed=listener.get("pushed", 0),
            pending=listener.get("pending", 0),
            voice=f"{_ago(now - last_voice)} ago" if last_voice else "never",
            up=_ago(now - float(listener.get("started_at") or now)),
        ),
        "      model {model}, language {language}, pid {pid}, session {session}".format(
            model=listener.get("model", "?"),
            language=listener.get("language", "?"),
            pid=listener.get("pid", "?"),
            session=str(listener.get("session_id", "?"))[:8],
        ),
    ]
    shown = str(listener.get("indicator") or "")
    if shown.startswith("failed"):
        lines.append(f"      on-screen indicator NOT SHOWN - {shown[8:]}")
    elif status == "listening" and shown == "shown":
        lines.append("      on-screen indicator shown")
    if listener.get("app_pid"):
        lines.append(f"      running in the app, pid {listener['app_pid']}")
    speaker_mode = listener.get("speaker_mode")
    if speaker_mode and speaker_mode != "off":
        counts = listener.get("speaker") or {}
        tally = ", ".join(
            f"{key} {counts[key]}"
            for key in ("owner", "unknown", "other", "inactive", "dropped")
            if counts.get(key)
        )
        lines.append(f"      speaker check: {speaker_mode}" + (f" ({tally})" if tally else ""))
    return "\n".join(lines)


def _active(listeners: list[dict]) -> dict | None:
    """The listener that holds the microphone, if any."""
    for listener in listeners:
        if listener.get("status") in ("listening", "paused", "starting", "error"):
            return listener
    return None


def _keeping(listeners: list[dict]) -> bool:
    """Whether a waiting listener holds ``mic.lock``, its device closed."""
    return any(item.get("detail") == grant.KEEPING for item in listeners)


# ---------------------------------------------------------------- commands


def cmd_status(args) -> int:
    listeners = config.listeners()
    if args.json:
        print(json.dumps({"listeners": listeners, "control": config.read_control()}))
        return 0
    mine = _mine(listeners)
    if mine:
        print(_describe(mine, listeners))
    else:
        print("ears: no listener is running for this session.")
        if not listeners:
            print(
                "      It starts with an interactive Claude Code session when the donna "
                "plugin is enabled."
            )
    print("      " + _voice_line(config.load()))
    print("      " + _voiceprint_line())
    for other in listeners:
        if other is not mine:
            print(
                "other session -> "
                + _describe(other, listeners).replace("\n", "\n                 ")
            )
    return 0


def _closed(listener: dict) -> bool:
    """Whether a listener says its device is closed. One of an older donna does
    not say: only the statuses it reaches after closing count."""
    if "device_open" in listener:
        return not listener["device_open"]
    return listener.get("status") in ("paused", "standby")


def _wait_closed(timeout: float) -> bool:
    """Until every listener says its device is closed. Call after `grant.pause`."""
    deadline = time.monotonic() + timeout
    while not all(_closed(item) for item in config.listeners()):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)
    return True


def _wait_for(status: str, timeout: float = 2.0, pid: int = 0, unmuted: bool = False) -> bool:
    """Until the listener holding the microphone, or listener ``pid``, says so.
    ``unmuted``: and says that no mute press is in force."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        listeners = config.listeners()
        if pid:
            found = next((item for item in listeners if item.get("pid") == pid), None)
        else:
            found = _active(listeners)
        if found and found.get("status") == status and not (unmuted and found.get("muted")):
            return True
        time.sleep(0.1)
    return False


def cmd_pause(args) -> int:  # noqa: ARG001
    # Not only while one holds the microphone: between holders, or in the middle
    # of a handover, a listener may be about to open it.
    if all(item.get("detail") == grant.UNATTENDED for item in config.listeners()):
        print("ears: no active listener to pause.")
        return 1
    grant.pause()
    confirmed = _wait_closed(timeout=2.0)
    print(
        "ears: paused - the microphone is closed"
        + ("." if confirmed else " (not confirmed yet; check `ears status`).")
        + " A spoken 'resume' cannot be heard: run `ears resume`."
    )
    return 0


def _cwd(pid: int) -> str:
    try:
        out = subprocess.run(
            ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    return next((line[1:] for line in out.splitlines() if line.startswith("n")), "")


def _old_holder_message(holder: dict) -> str:
    who = f"session {str(holder.get('session_id', '?'))[:8]}"
    claude_pid = int(holder.get("claude_pid") or 0)
    if claude_pid:
        cwd = _cwd(claude_pid)
        who += f" (Claude pid {claude_pid}" + (f", in {cwd})" if cwd else ")")
    return (
        f"ears: {who} holds the microphone and runs an older donna that cannot hand it over.\n"
        "      Restart that session, or run `ears stop` in it, to let go. This session is first "
        "in line."
    )


def _after_resume(pid: int, session_id: str) -> str:
    """Wait for the microphone to reach listener ``pid``, and say what happened.
    A later `ears resume` or `ears pause` may have taken this one's place."""
    superseded = (
        "ears: another session ran `ears resume` after this one, so the microphone goes "
        "there.\n      Run it here again to take it."
    )
    deadline = time.monotonic() + HANDOVER_WAIT_S
    while True:
        status = config.read_json(config.state_path(pid)).get("status")
        if status == "listening":
            return "ears: listening - this session has the microphone."
        if status is None:
            return "ears: this session's listener stopped; check `ears status`."
        # The grant before the switch: taking a grant unpauses, then removes it.
        granted = grant.read()
        if granted and not grant.names(granted, pid, session_id):
            return superseded
        if not granted and config.read_control()["paused"]:
            return "ears: `ears pause` ran after this resume; the microphone stays closed."
        if time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    listeners = config.listeners()
    if granted and _unconfirmed(granted, listeners):
        out = (
            "ears: resume requested, but the move cannot be confirmed yet: a `/bin/ps` lookup "
            "is failing.\n      The microphone does not move until it works; `ears status` shows "
            "it, and `ears pause` withdraws the request."
        )
        if _keeping(listeners):
            out += "\n      `ears stop` in the session keeping it closed lets go of it."
        return out
    if granted:
        return "ears: resume requested; this session is first in line. Check `ears status`."
    if status in ("starting", "error"):
        return "ears: this session has the microphone; not listening yet, check `ears status`."
    return superseded  # used up, and not by this listener


def cmd_resume(args) -> int:  # noqa: ARG001
    """The microphone goes to the session this runs in."""
    listeners = config.listeners()
    mine = _mine(listeners)
    if not mine:
        if not (_active(listeners) or _keeping(listeners)):
            print("ears: no active listener to resume.")
        else:
            print(
                "ears: no listener is running for this session, so it cannot take the "
                "microphone. Run `ears resume` in the session that should hear."
            )
        return 1
    if _active([mine]):
        grant.resume_holder()
        confirmed = _wait_for("listening", timeout=4.0, pid=mine["pid"], unmuted=True)
        print(
            "ears: listening again."
            if confirmed
            else "ears: resume requested; check `ears status`."
        )
        return 0
    if mine.get("detail") == grant.UNATTENDED:
        print("ears: this session is unattended; its listener never opens the microphone.")
        return 1
    if not grant.understands(mine):
        print(
            "ears: this session's listener runs an older donna that cannot take the "
            "microphone over; restart this session first."
        )
        return 1
    grant.write(mine["pid"], mine["session_id"])
    holder = _active([item for item in listeners if item is not mine])
    if holder and not grant.understands(holder):
        print(_old_holder_message(holder))
    else:
        print(_after_resume(mine["pid"], mine["session_id"]))
    return 0


# ----------------------------------------------------------------------------
def cmd_mic(args) -> int:
    """The app's switch: close the microphone, or open it for whichever session holds it.

    Unlike `ears resume` it runs outside any session, so it never moves the
    microphone. Returns 1 when the listener has not confirmed the change.
    """
    if args.state == "off":
        grant.pause()
        if not _wait_closed(timeout=4.0):
            print("ears: the microphone is not confirmed closed; check `ears status`.")
            return 1
        print("ears: the microphone is off.")
        return 0
    grant.set_control(paused=False, unmute_at=time.time())
    if not _active(config.listeners()):
        print("ears: the microphone is on; it opens when a session starts listening.")
        return 0
    if _wait_for("listening", timeout=4.0, unmuted=True):
        print("ears: the microphone is on.")
        return 0
    print("ears: the microphone is not open yet; check `ears status`.")
    return 1


# ----------------------------------------------------------------------------
def cmd_mode(args) -> int:
    active = _active(config.listeners())
    if not args.mode:
        current = (
            (active or {}).get("mode") or config.read_control()["mode"] or config.load()["mode"]
        )
        print(f"ears: mode is {current}")
        return 0
    grant.set_control(mode=args.mode)
    cfg = config.load()
    if args.mode == "notes":
        print(
            f"ears: notes mode - one digest every {int(float(cfg['notes_interval_s']))}s "
            "while people are talking."
        )
    else:
        print("ears: live mode - speech is pushed at each natural pause.")
    if not active:
        print("      (no active listener right now; a new session starts in its configured mode)")
    return 0


SPEAKER_HELP = {
    "off": "off - every voice is delivered, nothing is checked.",
    "shadow": "shadow - every segment is checked against your voiceprint and the verdict "
    "recorded in the transcript; every voice is still delivered.",
    "owner": "owner - only your voice is delivered; a short reply right after you "
    "is delivered marked [heard ... ?]; other voices are not transcribed.",
}


def cmd_speaker(args) -> int:
    active = _active(config.listeners())
    if not args.speaker:
        current = (
            (active or {}).get("speaker_mode")
            or config.read_control()["speaker"]
            or config.load()["speaker"]
        )
        print(f"ears: speaker check is {SPEAKER_HELP[current]}")
        print("      " + _voiceprint_line())
        return 0
    grant.set_control(speaker=args.speaker)
    print(f"ears: speaker check {SPEAKER_HELP[args.speaker]}")
    if args.speaker != "off":
        print("      " + _voiceprint_line())
    if not active:
        print("      (no active listener right now; a new session starts with the configured one)")
    return 0


def cmd_stop(args) -> int:
    listeners = config.listeners()
    mine = _mine(listeners)
    targets = listeners if args.all else ([mine] if mine else [])
    for listener in targets:
        try:
            os.kill(int(listener["pid"]), signal.SIGTERM)
        except (OSError, KeyError, ValueError):
            pass
    from . import voice

    if args.all:
        voice.stop_server()
    else:
        voice.release(voice.owner_pid())
    if not args.quiet:
        print(f"ears: stopped {len(targets)} listener(s)." if targets else "ears: nothing to stop.")
    return 0


def _speak_setting(cfg: dict) -> bool:
    """Whether spoken replies are on: the session's switch, else the setting."""
    chosen = config.read_control()["speak"]
    return bool(cfg["speak"]) if chosen is None else chosen


def _voice_line(cfg: dict) -> str:
    from . import voice

    line = "spoken replies " + ("on" if _speak_setting(cfg) else "off")
    if str(cfg["voice_engine"]).lower() == "say":
        return line + "; voice: macOS built-in"
    state = voice.server_state()
    loaded = {"ready": "ready", "loading": "loading"}.get((state or {}).get("status"), "not loaded")
    return line + f"; voice {cfg['voice']} (kokoro): {loaded}"


def cmd_say(args) -> int:
    from . import voice

    text = " ".join(args.text).strip()
    if not text and not sys.stdin.isatty():
        text = sys.stdin.read()
    try:
        result = voice.say(
            text,
            config.load(),
            voice_name=args.voice or "",
            speed=args.speed or 0.0,
            wait=args.wait,
        )
    except voice.VoiceError as exc:
        print(f"ears: could not speak: {exc}", file=sys.stderr)
        return 1
    print(voice.describe(result))
    return 0


def cmd_voice(args) -> int:
    from . import voice

    cfg = config.load()
    if args.action == "on":
        grant.set_control(speak=True)
        if str(cfg["voice_engine"]).lower() != "say":
            try:
                voice.warm()  # so the first reply does not wait for the model
            except voice.VoiceError as exc:
                print(f"ears: {exc}; the macOS voice will be used instead.")
        print("ears: " + _voice_line(cfg) + '. `ears say "..."` speaks.')
    elif args.action == "off":
        grant.set_control(speak=False)
        voice.hush()
        print("ears: spoken replies off.")
    elif args.action == "stop":
        print("ears: stopped speaking." if voice.hush() else "ears: nothing was being said.")
    else:
        print("ears: " + _voice_line(cfg))
    return 0


def _transcript_file(session: str | None) -> Path | None:
    directory = config.sessions_dir()
    candidates: list[str] = []
    if session:
        candidates.append(session)
    else:
        if os.environ.get("CLAUDE_CODE_SESSION_ID"):
            candidates.append(os.environ["CLAUDE_CODE_SESSION_ID"])
        mine = _mine(config.listeners())
        if mine and mine.get("session_id"):
            candidates.append(str(mine["session_id"]))
    for candidate in candidates:
        matches = sorted(directory.glob(f"{candidate}*.jsonl"))
        if matches:
            return matches[0]
    if session:
        return None
    try:
        files = sorted(directory.glob("*.jsonl"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    return files[-1] if files else None


def _read_transcript(path: Path) -> list[dict]:
    records = []
    try:
        with open(path) as handle:
            for line in handle:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("text"):
                    records.append(record)
    except OSError:
        pass
    return records


def _print_records(records: list[dict]) -> None:
    today = time.strftime("%Y-%m-%d")
    for record in records:
        when = time.localtime(float(record.get("t0") or 0))
        day = time.strftime("%Y-%m-%d", when)
        stamp = time.strftime("%H:%M:%S", when)
        if day != today:
            stamp = f"{day} {stamp}"
        language = record.get("lang") or ""
        tag = f" {language}" if language and language != "en" else ""
        if (record.get("speaker") or {}).get("route") == "unverified":
            tag += " ?"
        print(f"[heard {stamp}{tag}] {record['text']}")


def cmd_tail(args) -> int:
    path = _transcript_file(args.session)
    if not path:
        print("ears: nothing has been heard yet.")
        return 0
    records = _read_transcript(path)
    _print_records(records[-args.n :])
    if not records:
        print("ears: nothing has been heard yet.")
    return 0


def _parse_since(spec: str) -> float | None:
    """'15m', '2h', '90s' or '14:30' (today) as a wall-clock timestamp."""
    spec = spec.strip().lower()
    units = {"s": 1, "m": 60, "h": 3600}
    try:
        if spec and spec[-1] in units:
            return time.time() - float(spec[:-1]) * units[spec[-1]]
        if ":" in spec:
            parts = [int(p) for p in spec.split(":")]
            now = time.localtime()
            return time.mktime(
                (
                    now.tm_year,
                    now.tm_mon,
                    now.tm_mday,
                    parts[0],
                    parts[1],
                    parts[2] if len(parts) > 2 else 0,
                    0,
                    0,
                    -1,
                )  # fmt: skip
            )
        return time.time() - float(spec) * 60
    except (ValueError, IndexError):
        return None


def cmd_since(args) -> int:
    start = _parse_since(args.when)
    if start is None:
        print("ears: give a span like 15m, 2h or 90s, or a time like 14:30.", file=sys.stderr)
        return 2
    path = _transcript_file(args.session)
    records = (
        [r for r in _read_transcript(path) if float(r.get("t1") or 0) >= start] if path else []
    )
    if not records:
        print(f"ears: nothing heard since {time.strftime('%H:%M:%S', time.localtime(start))}.")
        return 0
    _print_records(records)
    return 0


def cmd_context(args) -> int:  # noqa: ARG001
    """SessionStart hook: tell the model what the transcript lines are."""
    hook: dict = {}
    if not sys.stdin.isatty():
        try:
            hook = json.load(sys.stdin)
        except ValueError:
            hook = {}
    # Monitors only run in interactive sessions. In a headless run (`claude -p`,
    # the Agent SDK) there is no listener, so saying "the microphone is on"
    # would be untrue. Claude Code marks those runs in the hook's environment.
    if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "cli").startswith("sdk"):
        return 0
    if os.environ.get("CLAUDE_CODE_SESSION_ATTENDED", "1").lower() in ("0", "false"):
        return 0
    source = hook.get("source", "startup")
    listeners = config.listeners()
    mine = _mine(listeners)
    other = _active([item for item in listeners if item is not mine])
    cfg = config.load()
    # At startup the listener has not yet reset the switches for this session.
    speak = bool(cfg["speak"]) if source == "startup" else _speak_setting(cfg)
    paused = config.read_control()["paused"]  # outlasts the session that paused
    kept = _keeping(listeners)
    if kept:
        note = KEPT_NOTE
    elif other:
        note = STANDBY_PAUSED_NOTE if paused else STANDBY_NOTE
    else:
        note = PAUSED_NOTE if paused else ""
    context = protocol() + note + f"\nSpoken replies are {'ON' if speak else 'OFF'} right now.\n"
    out: dict = {
        "hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": context}
    }
    if source in ("startup", "resume"):
        if kept:
            out["systemMessage"] = (
                "donna ears: standby - the microphone is kept closed because the session "
                "`ears resume` named cannot be confirmed (`ears status` shows it)"
            )
        elif other and paused:
            out["systemMessage"] = (
                "donna ears: standby, and the microphone is paused - another Claude Code session "
                "holds it, and it stays closed until `ears resume` (run here, it takes the "
                "microphone)"
            )
        elif other:
            out["systemMessage"] = (
                "donna ears: standby - another Claude Code session holds the microphone "
                "(`ears resume` takes it)"
            )
        elif paused:
            out["systemMessage"] = (
                "donna ears: paused - the microphone stays closed until `ears resume`"
            )
        else:
            out["systemMessage"] = (
                "donna ears: the microphone is live for this session "
                "(`ears pause` closes it, `ears status` shows what it is doing)"
            )
    print(json.dumps(out))
    return 0


def cmd_doctor(args) -> int:
    from . import audio, stt

    config.ensure_dirs()
    cfg = config.load()
    healthy = True

    def report(good: bool, label: str, detail: str) -> None:
        nonlocal healthy
        healthy = healthy and good
        print(f"{'ok  ' if good else 'FAIL'}  {label}: {detail}")

    binary = stt.find_server_binary()
    report(bool(binary), "whisper-server", binary or "not found - brew install whisper-cpp")
    model = stt.model_path(cfg)
    if not model.exists() and args.download and stt.model_is_named(cfg):
        print(f"      downloading {cfg['model']} ...")
        try:
            stt.download_model(cfg)
        except (stt.SttError, subprocess.SubprocessError, OSError) as exc:
            print(f"      download failed: {exc}")
    if model.exists():
        report(True, "speech model", f"{model} ({model.stat().st_size / 1e6:.0f} MB)")
    else:
        report(
            False,
            "speech model",
            f"{model} is missing - it downloads on first use, or run `ears doctor --download`",
        )
    try:
        inputs = audio.list_inputs()
    except Exception as exc:  # noqa: BLE001
        inputs = []
        report(False, "audio", f"cannot query devices: {exc}")
    report(bool(inputs), "input devices", f"{len(inputs)} found")
    for device in inputs:
        print(f"        {'*' if device['default'] else ' '} {device['name']}")
    hint = str(cfg["device"]).strip()
    print(f"      device setting: {hint or '(follow the macOS default input, marked *)'}")
    print(
        "      macOS grants the microphone per terminal app "
        f"({os.environ.get('TERM_PROGRAM') or 'unknown'}): "
        "System Settings > Privacy & Security > Microphone"
    )
    from . import indicator, voice

    pill = indicator.mode(cfg)
    if sys.platform != "darwin":
        print("      on-screen indicator: macOS only")
    elif pill == "off":
        print("      on-screen indicator: off (`indicator` setting)")
    elif os.access(indicator.binary_path(), os.X_OK):
        report(True, "on-screen indicator", f"{pill}, built")
    elif indicator.find_swiftc():
        report(True, "on-screen indicator", f"{pill}; it is compiled on first use")
    else:
        report(
            False,
            "on-screen indicator",
            "the Swift compiler is missing, so it cannot be built - xcode-select --install",
        )

    engine = str(cfg["voice_engine"]).lower()
    if engine == "say":
        report(bool(voice.shutil.which("say")), "speech output", "the macOS built-in voice")
    else:
        uv = voice.find_uv()
        report(
            bool(uv),
            "speech output",
            f"Kokoro, voice {cfg['voice']}; loads on the first `ears say` (server: "
            f"{(voice.server_state() or {}).get('status', 'not running')})"
            if uv
            else "uv not found - the macOS voice will be used",
        )
    listeners = config.listeners()
    active = _active(listeners)
    print(
        "      listeners: "
        + (
            ", ".join(f"pid {item.get('pid')} {item.get('status')}" for item in listeners)
            if listeners
            else "none running"
        )
    )
    print(f"      state: {config.ears_dir()}   log: {config.log_path()}")

    if args.mic_test:
        if active and active.get("status") == "listening":
            print("      mic test skipped: a listener already has the microphone open")
        else:
            import numpy as np

            print("      mic test: recording 3 seconds ...")
            source = audio.MicSource(hint)
            try:
                source.open()
                frames = []
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    frame = source.read(timeout=0.5)
                    if frame is not None:
                        frames.append(frame)
            except audio.SourceError as exc:
                report(False, "mic test", str(exc))
                frames = []
            finally:
                source.close()
            if frames:
                peak = float(np.abs(np.concatenate(frames)).max())
                if peak == 0.0:
                    report(False, "mic test", f"{source.name}: pure silence - permission missing?")
                else:
                    level = 20 * np.log10(peak)
                    report(True, "mic test", f"{source.name}: peak {level:.0f} dBFS")
    return 0 if healthy else 1


def _voiceprint_line() -> str:
    from . import voiceprint

    try:
        profile = voiceprint.load()
    except voiceprint.ProfileError as exc:
        return f"voiceprint: unusable ({exc})"
    if profile is None or not profile.devices:
        return "voiceprint: none (ears enroll --device NAME clip.wav ...)"
    devices = ", ".join(
        f"{name} ({'calibrated' if entry.calibrated else 'not calibrated'})"
        for name, entry in sorted(profile.devices.items())
    )
    return f"voiceprint: {devices}; model {profile.model.name}"


def cmd_enroll(args) -> int:
    from . import voiceprint

    if args.delete:
        removed = voiceprint.delete()
        print("ears: voiceprint deleted." if removed else "ears: there was no voiceprint.")
        return 0
    if args.list:
        print("ears: " + _voiceprint_line())
        return 0
    if not args.device or not args.files:
        print("ears: enroll needs --device NAME and at least one recording of your speech")
        return 2
    from . import enroll, speaker_models

    model = args.model or speaker_models.DEFAULT
    try:
        report = enroll.enroll(args.files, args.device, model, replace=args.replace)
    except enroll.EnrollError as exc:
        print(f"ears: {exc}")
        return 1
    for line in enroll.describe(report):
        print(line)
    return 0


def cmd_calibrate(args) -> int:
    from . import enroll

    try:
        result = enroll.calibrate_device(
            args.device,
            args.owner,
            args.others,
            write=args.write,
            max_s=float(config.load()["speaker_max_s"]),
            force=args.force,
        )
    except enroll.EnrollError as exc:
        print(f"ears: {exc}")
        return 1
    for line in enroll.describe_calibration(result):
        print(line)
    return 1 if result.refused else 0


def cmd_listen(args) -> int:
    from . import listen

    return listen.main(args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ears",
        description="donna ears: live microphone transcripts pushed into a Claude Code session.",
    )
    parser.add_argument("--version", action="version", version=f"donna ears {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="command")

    p = sub.add_parser("status", help="what the listener is doing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("pause", help="close the microphone")
    p.set_defaults(func=cmd_pause)

    p = sub.add_parser("resume", help="open the microphone again")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser("mic", help="on, off: the app's switch, for whichever session listens")
    p.add_argument("state", choices=("on", "off"))
    p.set_defaults(func=cmd_mic)

    p = sub.add_parser("mode", help="live: push at each pause; notes: one digest per minute")
    p.add_argument("mode", nargs="?", choices=config.MODES)
    p.set_defaults(func=cmd_mode)

    p = sub.add_parser("tail", help="the last utterances heard in this session")
    p.add_argument("-n", type=int, default=20)
    p.add_argument("--session", help="session id (or its first characters)")
    p.set_defaults(func=cmd_tail)

    p = sub.add_parser("since", help="everything heard since 15m / 2h / 90s / 14:30")
    p.add_argument("when", nargs="?", default="10m")
    p.add_argument("--session", help="session id (or its first characters)")
    p.set_defaults(func=cmd_since)

    p = sub.add_parser("doctor", help="check the installation")
    p.add_argument("--mic-test", action="store_true", help="record 3 seconds and report the level")
    p.add_argument("--download", action="store_true", help="fetch the speech model if missing")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("stop", help="stop this session's listener")
    p.add_argument("--all", action="store_true", help="stop every listener")
    p.add_argument("--quiet", action="store_true")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("say", help="speak text aloud (your reply, in your own words)")
    p.add_argument("text", nargs="*", help="what to say; read from stdin when omitted")
    p.add_argument("--voice", help="Kokoro voice: af_heart, bm_george, pf_dora ...")
    p.add_argument("--speed", type=float, help="1.0 is normal")
    p.add_argument("--wait", action="store_true", help="return once it has been said")
    p.set_defaults(func=cmd_say)

    p = sub.add_parser("voice", help="spoken replies: on, off, stop (what is being said)")
    p.add_argument("action", nargs="?", choices=("on", "off", "stop", "status"), default="status")
    p.set_defaults(func=cmd_voice)

    p = sub.add_parser("speaker", help="whose voice is delivered: off, shadow, owner")
    p.add_argument("speaker", nargs="?", choices=config.SPEAKER_MODES)
    p.set_defaults(func=cmd_speaker)

    p = sub.add_parser("enroll", help="make your voiceprint for one microphone from recordings")
    p.add_argument("files", nargs="*", help="recordings of your own speech (any audio format)")
    p.add_argument("--device", help="the input device they were recorded on (see `ears status`)")
    p.add_argument("--model", help=argparse.SUPPRESS)
    p.add_argument("--replace", action="store_true", help="start a new voiceprint")
    p.add_argument("--list", action="store_true", help="show which devices are enrolled")
    p.add_argument("--delete", action="store_true", help="delete the voiceprint")
    p.set_defaults(func=cmd_enroll)

    p = sub.add_parser("calibrate", help="set a microphone's owner-only thresholds")
    p.add_argument("--device", required=True, help="an enrolled device")
    p.add_argument("--owner", nargs="+", required=True, help="held-out recordings of you")
    p.add_argument("--others", nargs="+", required=True, help="recordings of other voices")
    p.add_argument("--write", action="store_true", help="save the proposed thresholds")
    p.add_argument("--force", action="store_true", help="with --write: save despite problems")
    p.set_defaults(func=cmd_calibrate)

    p = sub.add_parser("listen", help="run the listener (Claude Code starts this as a monitor)")
    p.add_argument("--input-file", help="play an audio file instead of opening the microphone")
    p.add_argument("--exit-at-eof", action="store_true", help="with --input-file: stop at the end")
    p.add_argument(
        "--fast", action="store_true", help="with --input-file: do not pace in real time"
    )
    p.set_defaults(func=cmd_listen)

    p = sub.add_parser("context", help="SessionStart hook: print the protocol for the model")
    p.set_defaults(func=cmd_context)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    if os.environ.get("EARS_INPUT_FILE") and args.command == "listen" and not args.input_file:
        args.input_file = os.environ["EARS_INPUT_FILE"]
    config.ensure_dirs()
    return int(args.func(args) or 0)
