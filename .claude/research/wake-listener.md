# Wake listener: design (issue #3)

Written 2026-12-01 on `docs/3-wake-listener-design`, branched from
`voice-biometrics`. The owner asked for a short written design that compares
openWakeWord and sherpa-onnx for the key phrase before any code is written.
That is this file. **No code is written yet, and nothing here has been run.**
Any figure marked **verify** comes from upstream documentation and still has
to be measured on the Mac.

`WAKE_WORD_LUNA.txt` (2026-11-24), which the issue cites, is not in the
repository. This design takes from it only what the issue quotes: a
low-resource listener separate from the transcription system, openWakeWord and
sherpa-onnx as the candidates, Picovoice excluded, and a background service
started at login.

## 1. What the owner decided

| Question | Answer (issue #3 comments) |
| --- | --- |
| Phrase | **"I love you 3000"**. It replaces every other wake phrase, including "Hey {agent}" and "Hey Luna". |
| Where it lives | New development: a wake listener separate from `ears listen`. |
| Phrase heard while ears is off, **no Claude session running** | Open a new Warp window with a new tmux session and a new Claude in it, preferably on Haiku. |
| Phrase heard while ears is off, **at least one session running** | The session that held the microphone lock before `ears pause` resumes. No new session is started. |
| Whose voice | Anyone's, for now. Limiting it to the owner waits for voice biometrics. |
| Order of work | This design first, then code. |

The owner's words for the two launch rows and the voice row (issue #3, the
2026-12-01 correction, quoted as written): "when we have no sessions running,
a new warp and new tmux session and a new claude session should start;
preferably with haiku. when at least one claude session is one, there should
be at least one session that had the "lock" before "ears pause"; that one
should tesume", and "not now, we need voice biometrics and tecognition;
anyone can start". That correction withdraws the earlier reading "always
start a new session"; do not build from it.

## 2. What the base branch already gives us

- **The session to resume is already well defined.** `ears pause` closes the
  microphone, but the listener keeps `mic.lock` (`listen.py` `_capture`
  L391-398: a pause only calls `source.close()`). So "the session that had the
  lock before `ears pause`" is the current lock holder, and there is at most
  one. `control.json` is the switch it reads every 0.3 s, and it records that
  holder's session id. Resuming it by voice must **not** be what `ears
  resume` does: `config.write_control()` is a separate read, merge and
  replace (`config.py` L216-221), so the holder can change between the wake
  listener's check and its write, and a successor's `_serve` may have just
  initialised `control.json` (`listen.py` L297-304). The wake listener
  instead leaves a request that only the paused holder itself applies (§4.3,
  I3).
- **State files are advisory snapshots, not proof of who holds the lock.**
  Only the process holding `mic.lock` reaches `_serve`/`_capture`, which
  write `starting`, `listening`, `paused` or `error`, but the file lags the
  lock both ways: `run` takes the lock (L256) before `_serve` publishes
  `starting` (L305, after a `control.json` write), and `run`'s `finally`
  releases the lock (L270) before it unlinks the state file (L272).
  `config.listeners()` (`config.py` L253) only checks that each file's `pid`
  is alive, and `cli._active` (`cli.py` L137) returns the first file in one
  of those four states; neither looks at the lock. So a row can show a
  holder that has just let go, or no holder while one already holds it. The
  wake listener uses the table only to decide whether to arm (§4.1); every
  action it takes is validated by the holder itself (§4.3, I3) or needs more
  evidence (I2). The other live states are both `standby`:
  `detail="another session holds the microphone"` (attended, retrying
  `mic.lock` every 2.0 s, `run` L256-262) and `detail="unattended session"`
  (never takes the lock, L252).
- **`error` is a lock holder, not a leftover.** `_capture` writes it when
  `source.open()` fails (L419-428) and keeps retrying with backoff up to 30 s,
  still holding the lock. A fatal error (`_fatal`, L283-291) also writes
  `error`, but only while that listener shuts down: `run`'s `finally` releases
  the lock and deletes `listener-<pid>.json`, and `bin/ears` does not restart
  on exit 75. A session whose listener died fatally, or was stopped with
  `ears stop`, has **no listener file at all**.
- **What happens when the holder exits.** The kernel releases its `flock`; an
  attended standby listener takes it within 2 s, and `_serve` writes
  `paused=False` because `control.json` names another session. So "sessions
  running, holder gone" heals itself, but for up to 2 s the wake listener sees
  attended standby listeners and no holder. It must not launch in that window
  (§4.1).
- **The pieces this needs already exist:** Silero VAD, onnxruntime, numpy,
  `indicator.GuardedSource`, the `FileLock`, and the file-fed test harness
  (`--input-file`, `audio.FileSource`).

## 3. The two candidates for "I love you 3000"

| | **sherpa-onnx keyword spotter** | **openWakeWord** |
| --- | --- | --- |
| How a phrase is added | **Open vocabulary.** The phrase is typed in, then converted to the model's BPE tokens with `sherpa-onnx-cli text2token`. A tiny streaming transducer (Zipformer) decodes, and its search can only output a listed keyword or nothing. No training. | **One trained model per phrase.** No pretrained model covers this phrase, so we would train one: several thousand synthetic clips from TTS, plus negative audio (the shipped models used ~30,000 h). Upstream's Colab takes under an hour but "may be low" quality; the full notebook needs more work. |
| English model | `sherpa-onnx-kws-zipformer-gigaspeech-3.3M-2024-01-01`. 3.3 M parameters, archive 17.6 MB, encoder 12 MB fp32 or 4.6 MB int8. Trained on GigaSpeech XL (10,000 h). | Shared melspectrogram and Google speech-embedding backbone, plus a small classifier per phrase. 80 ms frames at 16 kHz. Upstream reports 15-20 models in real time on one Raspberry Pi 3 core. |
| Tuning | Per keyword: a boosting score (`:1.5`) and a trigger threshold (`#0.35`). Defaults are 1.0 and 0.25. Spelling variants are just extra lines, for example `I LOVE YOU THREE THOUSAND` and `I LOVE YOU THREE THOUSANDS`. | One score in [0,1] per frame, default threshold 0.5. Optional Silero VAD gate (`vad_threshold`). Optional per-voice "verifier" models, which would be a second stage for owner-only later. |
| Changing the phrase later | Edit one line in a text file. | Retrain. |
| Code licence | Apache-2.0 | Apache-2.0 |
| Model licence | Comes from GigaSpeech's terms, not the runtime's: **verify** before shipping. | The shipped models are **CC BY-NC-SA 4.0**. A custom model's terms depend on the negative data used to train it: **verify**. |
| Python dependency | The `sherpa-onnx` wheel, which brings its own ONNX Runtime. The orchestrator reports macOS arm64 wheels for cp311-cp315 for 2.0.3 (PyPI is not reachable from the sandbox, so not re-checked here). **Verify** it loads next to `onnxruntime`; the wake listener's own environment (§4) keeps it out of `ears listen` either way. | The released 0.6.0 declares `tflite-runtime` on Linux only; `ai-edge-litert` on macOS is on `main`, still labelled 0.6.0, unreleased. Both need `scipy`, `scikit-learn`, `tqdm` and `requests`. The last release was 2024-02. Or we skip the package and run its three ONNX graphs on our own onnxruntime, the way `speaker.py` reimplements sherpa's speaker front end. |
| Upstream activity | Released v2.0.3 on 2026-11-22. We already use its speaker models and matched its fbank. | Repository last pushed 2025-12, last release 2024-02. |

**Risks specific to this phrase.**

- "I love you" is common speech, so the spotter must need the whole phrase.
  For sherpa-onnx, the keyword is one token sequence and partial paths should
  not trigger (**verify**: not stated upstream; the near-miss set in §6
  measures it). For openWakeWord, the negative set must contain "I love
  you", "I love you too" and "three thousand" on their own.
- The phrase is long: about seven syllables, ~1.5 s. A long phrase helps
  against false accepts. **Verify** that openWakeWord's fixed input window
  covers all of it.
- People say "3000" as "three thousand". The sherpa keyword list spells it out
  that way. For openWakeWord, the TTS text must do the same.

### Recommendation

**Try the sherpa-onnx keyword spotter first.** It needs no training, data or
GPU. The phrase can be changed without retraining, which matters because it
has already changed twice ("Oh my god, Donna", then "Hey Luna"). It has a
small English model (3.3 M parameters; its always-on CPU and memory are
**verify**, measured in §6), the runtime licence is clean, and the project
already depends on sherpa's model releases.

Keep openWakeWord as the fallback, run as bare ONNX graphs on our own
onnxruntime, for the case where sherpa misses the targets in §6 and tuning its
threshold and boost does not fix that. Picovoice stays excluded.

The choice is made by the bake-off in §6, not by this table.

## 4. Shape of the wake listener

```
login ─► wake service (LaunchAgent, KeepAlive)
           │ every 0.5 s: config.listeners() ─► state table §4.1
           │
           ├─ ARMED (holder paused; or no session, see I2) and mic-open.lock free
           │  and no live mic-want ─► take mic-open.lock, open the mic (§4.2)
           │       16 kHz mono ─► (Silero VAD gate) ─► keyword spotter
           │                                           │ "I love you 3000"
           │                                           ▼
           │       close own microphone, release mic-open.lock, then act:
           │         • holder paused ─► run/wake-resume.json for that pid;
           │                             the holder applies it itself (I3)
           │         • no session    ─► launch, only if I2 holds and the owner
           │                             agreed (§5.1); else log and do nothing
           │
           └─ any other state ─► microphone CLOSED, idle
```

- **A separate process from `ears listen`.** One wake service per user is
  enough, guaranteed by `run/wake.lock` (a `FileLock`). That lock says only
  "the wake service is running"; it has nothing to do with the microphone.
  It has its own uv inline-metadata entry script, as `lib/speak.py` does for
  the voice server, so `sherpa-onnx` never enters `ears.py`'s environment
  (which `tests/test_plugin_layout.py` pins to `pyproject.toml`) and nothing
  from Kokoro or PyTorch enters its own, per CLAUDE.md.
- **No pill, no microphone, whatever `indicator` says.** Today
  `GuardedSource.open()` opens the device even when `Indicator.show()` fails,
  unless `indicator` is `require` (`indicator.py` L296-301); `ears listen`
  makes the default `on` tolerable by shouting into its session and checking
  `ensure()` every 2 s. The wake listener has no session to shout into, so it
  always fails closed: its `Indicator` is built with `required=True`
  regardless of the configured mode, and it opens only through
  `GuardedSource`. It never calls `ensure()` with the device open:
  `ensure()` calls `show()` when the widget has died (`indicator.py`
  L265-272), and `show()` can wait for two 3 s acknowledgements
  (`ACK_TIMEOUT_S`, L39; L233-252), all with the microphone open. Instead,
  between frames (every 100 ms at most) it checks a new non-blocking
  `Indicator.alive()` (shown, and the widget process has not exited; no
  I/O), and when that is false it closes the device and releases
  `mic-open.lock` first, then tries to bring the pill back with the device
  closed, and reopens only through `GuardedSource.open()` once `show()` is
  acknowledged (I5). If `indicator` is `off`,
  or the platform has no pill (`indicator.mode` returns `off` off macOS), the
  wake listener never opens the microphone and logs why once. This needs three
  small changes to `Indicator`: a `required` override, `alive()`, and the
  pill text,
  which is hard-coded to "<title> · mic on" (L197), so that it can read
  "<title> · waiting for the phrase".
- **Nothing that is heard is kept.** Audio stays in a rolling buffer of a few
  seconds in memory. There is no transcript, no session file and no stdout,
  because the wake listener is not a monitor and has no event stream. The log
  gets only `wake: detected action=resume|launch` (plus a score where the
  backend has one; sherpa-onnx's `KeywordResult` has none) and lifecycle
  lines, never the keyword text. The spotter's only output is the keyword or
  nothing, so other speech never becomes text at all. That covers scenario 2.
- **Scenario 3: the phrase while ears is on.** The wake listener's mic is
  closed then, so `ears listen` hears the phrase. `textfilter` gets a rule that
  drops an utterance that is only the key phrase (with "3000" in words or
  digits) before it is batched. It reads the phrase from the same
  configuration as the spotter, so changing the phrase changes both. Ears
  stays on and nothing reaches the model.
- **Launching a session.** Run `tmux new-session -d -s donna-<time> 'claude
  --model haiku'`, then open Warp attached to it through a Warp launch
  configuration (**verify** the mechanism: a `warp://launch/...` URI or `open
  -a Warp` with a command). The commands are configurable, with these as
  defaults. A cooldown (30 s) stops a repeated phrase from opening several
  windows.
- **Installing it.** `scripts/install.sh --wake` writes the LaunchAgent plist
  to `~/Library/LaunchAgents` and `--uninstall` removes it. That is user
  configuration outside the repository, so the installer asks first. launchd
  starts agents with `PATH=/usr/bin:/bin:/usr/sbin:/sbin`, so the plist sets
  `PATH` to include the directories where the installer found `uv`, `tmux`
  and `claude`, and the launch command uses absolute paths. The plist points
  at a stable wrapper under `~/.donna/bin`, which every `install.sh` run
  rewrites to the current plugin cache, so moving the checkout or upgrading
  the plugin does not break it.
- **Microphone permission (risk, verify on the Mac).** macOS grants the
  microphone to the "responsible" app. A uv-run Python started by launchd may
  never show the prompt, and may be denied silently. If so, the service needs
  a small signed app bundle or helper as its responsible process. This is the
  first thing to prove on the Mac, before the spotter work, and only the
  owner can prove it (§6).

### 4.1 What "a Claude session is running" means, and every state

**Definition.** A Claude session is running when `config.listeners()`
returns at least one listener that is attended (not `standby` with
`detail="unattended session"`) and whose `claude_pid` is alive
(`config.pid_alive`). This is the only view of Claude sessions the code has,
and it is approximate: a listener records `claude_pid` from `CLAUDE_PID`, but
falls back to its parent's pid when that is unset, and `session_id` falls back
to `manual-<pid>` (`listen.py` L109-110, written at L150-151), so a hand-started
`ears listen` looks like a session. Its watchdog stops it within about 1 s of
`claude_pid` dying (`listen.py` `_watchdog`). The table is a snapshot (§2),
not a lock query. Under
`claude -p` monitors do not run and `CLAUDE_CODE_SESSION_ATTENDED=0`, so such
runs never count. A Claude session with no listener file (plugin disabled,
`ears stop`, fatal exit), or whose listener has taken `mic.lock` but not yet
published `starting`, is invisible here. So "no listener file" is not enough
to launch (I2); §5.1 asks the owner what else is.

| What `config.listeners()` shows | Meaning | Wake listener |
| --- | --- | --- |
| a holder `listening` or `starting` | ears is on | mic closed. `ears listen` hears the phrase; `textfilter` drops it (below). |
| a holder `paused` | ears is off, session running | **armed**. Phrase ⇒ a resume request addressed to that holder's `pid` and `session_id`, which the holder validates and applies (I3). The wake listener never writes `control.json`. |
| a holder `error` | the holder is retrying its own open, or shutting down fatally | mic closed, no launch, log once. A fatal holder disappears within seconds and the next row applies. |
| no holder, an attended `standby` | the holder just left; a standby takes over within 2 s | mic closed, no launch. If it lasts over 10 s, log it and keep waiting. |
| no holder, only unattended `standby`, or nothing | probably no Claude session running | **armed only for launch, and only under I2**. Phrase ⇒ check I2's evidence at that moment; launch, with a 30 s cooldown, only if it all holds and the owner has agreed to §5.1. Otherwise log `action=none reason=<which check>` and do nothing. Until the owner answers, the launch path ships disabled. |

After acting, the wake listener stays closed until the target reaches
`listening` (resume: up to 5 s; launch: up to 90 s), then follows the table
again. If the target never gets there, it logs that and re-arms.

### 4.2 One owner of the microphone device

Polling state files cannot keep two processes off the device: `_capture`
opens the device before it writes `listening`, and the device can be opened
again at any time, whatever the wake listener last saw: after a typed
`ears resume` the paused holder reopens it on its next control tick (0.3 s,
`listen.py` L385-391); a standby takes a released `mic.lock` on its next
retry (2 s, L256-263) and opens the device once `_serve` has started, with
no bound this design can rely on. So the design adds a real lock, nested
under the existing one:

- **`mic.lock` keeps its meaning**: the session that owns the microphone,
  held from before `_serve` until the listener exits, paused or not. The wake
  listener never holds it; its only contact is I2's non-blocking probe,
  taken and released at once, before a launch. That is what lets the paused
  holder stay "the session that had the lock before `ears pause`".
- **`run/mic-open.lock` (new, `FileLock`) is the device**: whoever has the
  device open holds it, and nobody opens the device without it. Lock order is
  `mic.lock` then `mic-open.lock`; the wake listener takes only the second.
  Like `mic.lock`, the kernel releases it however its holder dies.
- **`audio.MicSource` takes it, not `GuardedSource`.** `_serve` builds an
  `Indicator` only when its mode is not `off` (`listen.py` L307) and wraps
  `MicSource` in `GuardedSource` only when it has one (L344-346), so with
  `indicator = off` the listener opens the device without passing through
  `GuardedSource`; `ears doctor --mic-test` builds a bare `MicSource` too
  (`cli.py` L593). So the lock lives in `MicSource`: `claim()` takes it
  (idempotent), `open()` calls `claim()` before it opens the stream, and
  `close()` releases it after the stream is closed. `GuardedSource.open()`
  calls `inner.claim()` before `show()`, so the pill never waits on the lock,
  and its `close()` releases after `hide()`. Every live capture path (listener
  with the indicator on or off, wake listener, doctor) is covered, without
  touching the capture loop or the signal handler. Before trying, `claim()`
  writes `run/mic-want` with its pid and waits up to 2 s, retrying every 50
  ms; it removes `mic-want` once it has the lock. If the 2 s run out, it
  raises `SourceError`, which `_capture` already turns into `error` and a
  retry, and doctor reports.
- **Scope of the guarantee.** It is device-wide in that there is one lock
  whatever `device` names, so two Donna processes can never hold different
  inputs open at once. It covers only processes that open the microphone
  through `audio.MicSource` with the same `DONNA_HOME`; other apps (a call,
  a dictation tool) are not excluded, and do not need to be.
- **The wake listener yields.** It opens the device only after a
  non-blocking acquire of `mic-open.lock` succeeds and no `mic-want` names a
  live pid. While open, it checks `mic-want` between frames (every 100 ms at
  most) and, if a live pid wants the device, closes it, hides its pill,
  releases the lock and goes back to §4.1.
- **Handoff, paused holder → wake → holder.** Pause: the holder closes the
  device and releases `mic-open.lock`; the wake listener sees `paused`, takes
  the lock and opens. Phrase: the wake listener closes the device, releases
  the lock, writes the resume request (I3), and stays closed (§4.1). The
  holder's next 0.3 s control read applies it, takes the lock and opens. A typed `ears resume`
  goes the same way through `mic-want`. Launch: the same, with a new listener
  at the end.

**How the race is tested** (no microphone, §6): a stand-in device that
appends `open`/`close` with `time.monotonic_ns()` and the pid to a shared
file. In both processes it replaces the `sounddevice` module under the real
`audio.MicSource`, so the real lock is exercised (`--input-file` would bypass
`MicSource` altogether). The test runs twice: with `indicator = off`, where
`_serve` uses the bare `MicSource`, and with the mode set to `on` and a
stand-in widget around it in the real `GuardedSource` (the test sets the
mode, since `indicator.mode` is `off` off macOS). A real `ears
listen` holder and the wake listener run as separate processes in a private
`DONNA_HOME`. First a synchronized pass: 50 cycles, each waiting until the
holder's state is `paused` and the wake listener's device is open before
issuing a resume (alternately `ears resume` and the stand-in phrase), so
every handoff is exercised. Then a stress pass: `paused` toggled 200 times
at random intervals between 0 and 0.5 s (some pauses may be missed by the
0.3 s control poll; that is the point), with the wake listener killed by
`SIGKILL` once. Pass, in both: the open intervals never overlap, the holder
is `listening` within 0.5 s of every synchronized resume, and a killed wake
listener never keeps the holder off the device. A unit test covers the 2 s timeout with a
wake listener frozen by `SIGSTOP`: the holder reports `error` and does not
open.

### 4.3 Invariants the implementation must hold

Each row is a review finding turned into a rule; the test is part of §6.

| # | Invariant | Test |
| --- | --- | --- |
| I1 | A listener state file is an advisory snapshot. It may show a holder that has released `mic.lock`, or no holder while one holds it (§2). No action is taken on a row alone. | Unit, with a stand-in listener frozen by `SIGSTOP` (a) after taking `mic.lock`, before writing `starting`, and (b) after releasing it, before unlinking its `paused` file: the phrase launches nothing in (a) and changes no `control.json` in (b). |
| I2 | "No listener file" alone never launches. A launch needs every check of §5.1 at the moment of the phrase, and the owner's agreement (`wake_launch`); otherwise nothing happens and the reason is logged. | Unit, with stand-in processes and a stand-in `ps`: no listener file but (i) a live `claude` with no listener, (ii) `mic.lock` held by a listener that has not written `starting`, (iii) a standby that appears between the two reads, (iv) `wake_launch = false`: the launcher stand-in is never called. All checks pass: called once. |
| I3 | Resume is bound to the holder that was paused. The wake listener writes `run/wake-resume.json` (`pid`, `session_id`, `created_at`) atomically and nothing else. Only a listener in `_capture` that holds `mic.lock` acts on it, on its 0.3 s control tick: it claims the file by `os.rename` to a private name (so it is applied once), and if `pid` and `session_id` are its own and the request is under 2 s old, it calls `write_control(paused=False)` itself. Any other listener deletes it unapplied. Holding `mic.lock`, the holder cannot be replaced while it writes. Not in the signal handler. A typed `ears resume` is not this path: by the owner's ruling of 2026-12-05 ([issue #3](https://github.com/ei06125/agent-voice-system/issues/3#issuecomment-7437190996)) it gives the microphone to the session that runs it. | Integration, private `DONNA_HOME`: holder A paused; the wake listener reads the table and, after detection but before writing the request (a test hook holds it there), A is killed and a successor B takes `mic.lock` and initialises `control.json`. Then the request is written. Pass: B's `control.json` is byte-for-byte unchanged, the request is gone within 1 s, the wake log has `resume target gone`, and nothing is launched. Plus: an expired request and one naming the right pid but another `session_id` are both dropped. Run the listener lifecycle tests too (CLAUDE.md). |
| I4 | No Donna process opens an input stream without holding `mic-open.lock`, on every live capture path, indicator on or off. The lock is taken in `MicSource`, below `GuardedSource`. | The §4.2 race test, run with `indicator = off` (bare `MicSource`) and `on` (`GuardedSource`); plus a unit test that `ears doctor --mic-test` with the stand-in `sounddevice` waits on `mic-want`, the wake listener yields, and the two open intervals do not overlap. |
| I5 | On indicator loss the device closes before any attempt to restore the pill. Deadline: stream closed and `mic-open.lock` released within 0.5 s of the widget's death, whatever recovery takes. Reopen only after a confirmed `show()`. | Stand-in widget and stand-in `sounddevice`, `indicator` = `on` and `require`: (a) delayed recovery: the widget dies while open and its replacement acknowledges `on` only after 5 s; the device is closed within 0.5 s of the death, stays closed until the acknowledgement, then reopens. (b) permanent failure: the replacement never acknowledges; the device is closed within 0.5 s and not reopened in 20 s, and the log says why once. |

## 5. Proposed answers to what is still open (owner to confirm)

1. **Open: what proves "no Claude session is running"?** The owner
   authorised a launch only then (§1). The listener table cannot prove it: a
   session with the plugin disabled, after `ears stop` or a fatal listener
   error, or whose listener is between taking `mic.lock` and writing
   `starting`, has no row (§2, §4.1). **Proposed (I2):** launch only when, at
   the moment of the phrase, all of these hold: (a) no listener file in two
   table reads at least 2.5 s apart (longer than a standby's 2 s retry and
   the lock-to-`starting` gap); (b) a non-blocking probe of `mic.lock`
   succeeds, and is released at once (a standby that collides retries 2 s
   later); (c) no live process of this user named `claude`, found with
   `ps -U <uid> -o pid=,comm=` (`/bin/ps`, absolute). If (c) fails, the
   phrase does nothing and logs `action=none reason=claude-running`: a
   session without ears gets no new window next to it. The cost is that the
   phrase does nothing while any `claude` runs without a listener, including
   `claude -p` jobs. **Until the owner confirms this or chooses another rule,
   the launch path is built but disabled** (`wake_launch = false`), and the
   phrase in that row only logs. An `error` holder or an attended `standby`
   never leads to a launch (§4.1).
2. **Owner-only later:** once voice biometrics ships, run
   `ownercheck` on the buffered phrase audio before acting. Until then, as
   decided, anyone can say it.
3. **"Go deaf":** there is no such command in the code today. The wake listener
   is armed only in the two rows of §4.1 marked armed; a future "deaf"
   command must map onto one of those rows.

## 6. How it is tested and chosen (no live microphone)

CLAUDE.md: never open the microphone to test. Everything below runs from
files; no agent, test or hook opens a real microphone for this work.

- **The wake listener takes `--input-file`**, like `ears listen`, and builds
  an `audio.FileSource` from it instead of `audio.MicSource`. The tests'
  fixture replaces `sounddevice` with a stand-in that fails the test if a
  stream is created, so a wrong branch cannot reach the device; only the
  race test (§4.2) installs its recording stand-in device in its place.
- **The one live check is the owner's.** Whether launchd's process gets the
  microphone (§4) is a manual check the owner runs on the Mac when they
  choose, like `ears doctor --mic-test`: a `--mic-check` that opens the
  device for 2 s with the pill up, reports granted or denied, and keeps no
  audio. Agents only prepare it and ask; it is never in the test suite, the
  pre-commit hook or the bake-off.
- **Bake-off corpus.** For positives, `say -v <voice> -o` the phrase with every
  installed English macOS voice, at several rates, mixed with noise at 5-10
  dB, plus a few owner recordings when the owner offers them. For negatives,
  a few hours of public speech corpora and media, never recordings made in
  the house, plus the near-misses: "I love you", "I love you too", "three
  thousand", "I love you three times", "I love you so much". The corpus
  lives in the test-asset cache (`DONNA_TEST_ASSETS`, pinned by sha256) and is never committed. Owner
  recordings are biometric and private like transcripts: they stay in a local
  directory with mode 0700 under `DONNA_HOME`, appear in no committed manifest,
  are never fetched or uploaded, and the tests that use them skip when they
  are absent.
- **Targets** (openWakeWord's published bar): false rejects below 5%, false
  accepts below 0.5 per hour, detection latency under 1 s after the phrase
  ends, and CPU of the always-on process measured on the M-series Mac.
- **Acceptance tests** (pytest-bdd, `tests/features/wake_listener.feature`).
  These use a stand-in spotter and a `FileSource`, like the listener's tests:
  1. Paused lock holder plus the phrase: the holder sets `paused=False` in
     `control.json` itself, and the wake listener closed its source first.
  2. Paused plus other speech: no session file, no stdout, the log has
     lifecycle lines only, and the spotter output is discarded.
  3. Listener `listening`: the wake listener never opens its source, and
     `textfilter` drops a lone key-phrase utterance.
  4. No session, I2 satisfied and `wake_launch` on: the launcher stand-in is
     called once, and only once within the cooldown. I2's negative cases are
     in §4.3.
  5. Fail closed, for each of `indicator` = `off`, `on`, `require`: with a
     stand-in widget that never acknowledges `on`, the stand-in device is
     never opened; with one that dies while open, the tests of I5 (§4.3).
  6. The device-lock race test of §4.2, and the tests of I1-I5 (§4.3).
  7. One test per row of §4.1, built from state files written into the
     private `DONNA_HOME` (live pids from stand-in processes): a holder in
     `error`, attended `standby` with no holder, and a dead `claude_pid` each
     produce the row's action and nothing else; the phrase never launches
     while a holder or an attended standby exists.
  Tests never start Warp, tmux or Claude, and never touch the real home or
  a real system tool: the launcher and `PATH` lookups are stand-ins.
  `DONNA_HOME` is private, and temporary paths are compared after `realpath`
  (macOS `/var` → `/private/var`).

## 7. Order of work after this design is accepted

1. Ask the owner to run the `--mic-check` from a LaunchAgent on the Mac (§4,
   permission risk; §6: the owner runs it, not an agent).
2. Run the bake-off from files: sherpa-onnx first, openWakeWord only if needed.
3. `mic-open.lock` and `mic-want` in `audio.MicSource`, with the race test
   (§4.2); then the listener's lifecycle tests, as CLAUDE.md requires.
4. Wake service: the state table, GuardedSource, resume, log. TDD with the
   scenarios in §6.
5. `textfilter` key-phrase rule (scenario 3).
6. The launcher for Warp, tmux and Haiku, the cooldown and the I2 checks,
   disabled (`wake_launch = false`) until the owner answers §5.1.
7. `install.sh --wake`, then README and `ears status` showing the wake
   listener.

## Sources

- openWakeWord README and `setup.py`, v0.6.0:
  <https://github.com/dscripka/openWakeWord>
- sherpa-onnx keyword spotting docs and pretrained models:
  <https://github.com/k2-fsa/sherpa/tree/master/docs/source/onnx/kws>
- sherpa-onnx `KeywordSpotter` Python API (`keywords_score`,
  `keywords_threshold`, `num_trailing_blanks`) and
  `python-api-examples/keyword-spotter.py`:
  <https://github.com/k2-fsa/sherpa-onnx>
- KWS model release assets: <https://github.com/k2-fsa/sherpa-onnx/releases/tag/kws-models>
