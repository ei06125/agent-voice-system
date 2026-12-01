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

## 2. What the base branch already gives us

- **The session to resume is already well defined.** `ears pause` closes the
  microphone, but the listener keeps `mic.lock` (`listen.py`, `_capture`: a
  pause only calls `source.close()`). So "the session that had the lock before
  `ears pause`" is the current lock holder, and there is exactly one.
  `control.json` is the switch it reads every 0.3 s, and it records that
  holder's session id. Resuming it by voice is therefore the same thing `ears
  resume` does: `config.write_control(paused=False)`. No new IPC is needed.
- **Who is listening is already visible.** `config.listeners()` returns the
  state of every live listener (`listening`, `paused`, `standby`, `starting`,
  `error`) and clears out the files dead listeners left behind.
- **The open question mostly resolves itself.** The issue asks what should
  happen when sessions are running but none of them held the lock. When the
  holder exits, the kernel releases its `flock`. A standby listener then takes
  the lock, and `_serve` resets `paused=False` because `control.json` names
  another session. That listener starts listening by itself, so the wake
  listener never sees this case. Only sessions whose listener is in `error` or
  `standby/unattended` are left. §5 proposes treating that like "no session".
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
| Python dependency | The `sherpa-onnx` wheel, which brings its own ONNX Runtime. **Verify**: a cp314 macOS arm64 wheel exists (PyPI is not reachable from this sandbox), and it can be loaded next to the `onnxruntime` that the listener already imports. | `openwakeword` 0.6.0 requires `ai-edge-litert` on macOS, plus `scipy`, `scikit-learn`, `tqdm` and `requests`. The last release was 2024-02. Or we skip the package and run its three ONNX graphs on our own onnxruntime, the way `speaker.py` reimplements sherpa's speaker front end. |
| Upstream activity | Released v2.0.3 on 2026-11-22. We already use its speaker models and matched its fbank. | Repository last pushed 2025-12, last release 2024-02. |

**Risks specific to this phrase.**

- "I love you" is common speech, so the spotter must need the whole phrase.
  For sherpa-onnx, the keyword is one token sequence and partial paths do not
  trigger. For openWakeWord, the negative set must contain "I love you", "I
  love you too" and "three thousand" on their own.
- The phrase is long: about seven syllables, ~1.5 s. A long phrase helps
  against false accepts. **Verify** that openWakeWord's fixed input window
  covers all of it.
- People say "3000" as "three thousand". The sherpa keyword list spells it out
  that way. For openWakeWord, the TTS text must do the same.

### Recommendation

**Try the sherpa-onnx keyword spotter first.** It needs no training, data or
GPU. The phrase can be changed without retraining, which matters because it
has already changed twice ("Oh my god, Donna", then "Hey Luna"). It has an
English model that fits the always-on budget, the runtime licence is clean,
and the project already depends on sherpa's model releases.

Keep openWakeWord as the fallback, run as bare ONNX graphs on our own
onnxruntime, for the case where sherpa misses the targets in §6 and tuning its
threshold and boost does not fix that. Picovoice stays excluded.

The choice is made by the bake-off in §6, not by this table.

## 4. Shape of the wake listener

```
login ─► wake service (LaunchAgent, KeepAlive)
           │ every 0.5 s: config.listeners()
           │
           ├─ some listener is listening/starting ─► microphone CLOSED, idle
           │
           └─ none is listening ─► open the mic through GuardedSource
                   16 kHz mono ─► (Silero VAD gate) ─► keyword spotter
                                                       │ "I love you 3000"
                                                       ▼
                   close own microphone FIRST, then act:
                     • a paused lock holder exists ─► write_control(paused=False)
                     • otherwise ─► start Warp + tmux + `claude --model haiku`
```

- **A separate process from `ears listen`**, with its own lock
  (`run/wake.lock`) so only one runs at a time. It runs under the plugin's uv
  environment and imports nothing from the voice server's environment (Kokoro,
  PyTorch), per CLAUDE.md.
- **Only one of the two holds the microphone at any moment.** The wake
  listener opens the mic only when no listener is `listening` or `starting`.
  It closes it **before** it resumes a session or starts one.
- **The indicator rule holds.** The wake listener opens the mic only through
  `indicator.GuardedSource`, like the listener does. The pill gets a distinct
  state, for example "<title> · waiting for the phrase", so a closed
  transcription mic is never shown as "mic on" and never hidden either.
  `"indicator": "require"` keeps the wake listener closed too.
- **Nothing that is heard is kept.** Audio stays in a rolling buffer of a few
  seconds in memory. There is no transcript, no session file and no stdout,
  because the wake listener is not a monitor and has no event stream. The log
  gets only `wake: detected score=0.71 action=resume|launch` and lifecycle
  lines. The spotter's only output is the keyword or nothing, so other speech
  never becomes text at all. That covers scenario 2.
- **Scenario 3: the phrase while ears is on.** The wake listener's mic is
  closed then, so `ears listen` hears the phrase. `textfilter` gets a rule that
  drops an utterance that is only the key phrase (with "3000" in words or
  digits) before it is batched. Ears stays on and nothing reaches the model.
- **Launching a session.** Run `tmux new-session -d -s donna-<time> 'claude
  --model haiku'`, then open Warp attached to it through a Warp launch
  configuration (**verify** the mechanism: a `warp://launch/...` URI or `open
  -a Warp` with a command). The commands are configurable, with these as
  defaults. A cooldown (30 s) stops a repeated phrase from opening several
  windows.
- **Installing it.** `scripts/install.sh --wake` writes the LaunchAgent plist
  to `~/Library/LaunchAgents` and `--uninstall` removes it. That is user
  configuration outside the repository, so the installer asks first.
- **Microphone permission (risk, verify on the Mac).** macOS grants the
  microphone to the "responsible" app. A uv-run Python started by launchd may
  never show the prompt, and may be denied silently. If so, the service needs
  a small signed app bundle or helper as its responsible process. This is the
  first thing to prove on the Mac, before the spotter work.

## 5. Proposed answers to what is still open (owner to confirm)

1. **Sessions running, no paused lock holder** (only `error` or unattended
   listeners): treat it as "no session" and launch a new one. The log says why.
2. **Owner-only later:** once voice biometrics ships, run
   `ownercheck` on the buffered phrase audio before acting. Until then, as
   decided, anyone can say it.
3. **"Go deaf":** there is no such command in the code today. The wake listener
   treats any state with no `listening` listener as "ears is off", so pause,
   no listener at all, and any future "deaf" command are covered the same way.

## 6. How it is tested and chosen (no live microphone)

All of this runs from files, per CLAUDE.md.

- **Bake-off corpus.** For positives, `say -v <voice> -o` the phrase with every
  installed English macOS voice, at several rates, mixed with noise at 5-10
  dB, plus a few owner recordings when the owner offers them. For negatives,
  a few hours of ordinary speech and media, plus the near-misses: "I love
  you", "I love you too", "three thousand", "I love you three times", "I love
  you so much". The corpus lives in the test-asset cache
  (`DONNA_TEST_ASSETS`, pinned by sha256) and is never committed.
- **Targets** (openWakeWord's published bar): false rejects below 5%, false
  accepts below 0.5 per hour, detection latency under 1 s after the phrase
  ends, and CPU of the always-on process measured on the M-series Mac.
- **Acceptance tests** (pytest-bdd, `tests/features/wake_listener.feature`).
  These use a stand-in spotter and a `FileSource`, like the listener's tests:
  1. Paused lock holder plus the phrase: `control.json` gets `paused=False`,
     and the wake listener closed its source first.
  2. Paused plus other speech: no session file, no stdout, the log has
     lifecycle lines only, and the spotter output is discarded.
  3. Listener `listening`: the wake listener never opens its source, and
     `textfilter` drops a lone key-phrase utterance.
  4. No session: the launcher stand-in is called once, and only once within
     the cooldown.
  Tests never start Warp, tmux or Claude, and never touch the real home.
  `DONNA_HOME` is private, and temporary paths are compared after `realpath`
  (macOS `/var` → `/private/var`).

## 7. Order of work after this design is accepted

1. Prove the LaunchAgent gets the microphone on the Mac (§4, permission risk).
2. Run the bake-off from files: sherpa-onnx first, openWakeWord only if needed.
3. Wake service: the state watch, GuardedSource, resume, lock, log. TDD with
   the scenarios in §6.
4. `textfilter` key-phrase rule (scenario 3).
5. The launcher for Warp, tmux and Haiku, plus the cooldown.
6. `install.sh --wake`, then README and `ears status` showing the wake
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
