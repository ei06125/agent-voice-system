# DONNA

Ambient voice for Claude Code. While a session runs, the microphone is
transcribed on this machine and what it hears is pushed into the conversation.
Claude writes down what was said and what was meant, and acts on what was
addressed to it. Nothing is typed, nothing polls, and the microphone closes
when the session does. Claude can answer out loud too, in a local voice that
stops when you talk over it.

```
you, out loud:   "Hey Claude, can you run the test suite again?"

⏺ Monitor event: [heard 22:41:07] Hey Claude, can you run the test suite again? · Microphone transcript (donna ears)
⏺ Heard: you want the test suite run again. Running it now.
⏺ Bash(uv run pytest -q) ...
⏺ Bash(ears say "All hundred and eighty tests pass.")      <- in your headphones
```

## How it works

```
microphone ──▶ Silero VAD ──▶ whisper.cpp server ──▶ filter ──▶ batcher ──▶ stdout
 sounddevice    cuts audio     large-v3-turbo on      drops       waits for    │
 16 kHz mono    into           Metal, loaded once     Whisper's   a pause      │
                utterances     for the session        phantoms                 ▼
                                             Claude Code plugin monitor: every burst of
                                             lines becomes one notification that wakes
                                             the model, idle or mid-task
```

It is one process, `ears listen`, declared as a **plugin monitor**. Claude Code
starts it with the session, turns its stdout into notifications, and stops it
when the session ends. There is no queue, no socket, no hook polling a buffer
and no second Claude session: the harness does the delivery.

A `SessionStart` hook tells the model what the `[heard ...]` lines are and how
to treat them. A `SessionEnd` hook stops the listener, as a second line of
defence behind the harness's own SIGTERM.

### Speaking back

`ears say "..."` is the other direction. The first call starts a voice server
that keeps a [Kokoro](https://huggingface.co/hexgrad/Kokoro-82M) model warm on
Metal: about five seconds to load, under a second from the call to the first
sound after that. Replies are played in the order they were sent. It is a
separate process with its own, heavier environment, so a session that never
speaks never loads PyTorch.

Speaking and listening at once comes down to one question: can the microphone
hear the reply?

| Output | While a reply plays |
| --- | --- |
| Headphones (AirPods, a headset, the headphone jack) | The microphone stays open. Talk over the reply and it stops; what you said is delivered as usual. |
| Loudspeakers, or a device that is not recognised | The listener ignores the microphone until the reply has ended, because voice detection cannot tell the reply from you. `ears voice stop` cuts it short. |

While it plays, the voice server keeps a small flag file (`run/speaking.json`:
who is speaking, and whether through loudspeakers). The listener checks it for
every audio frame, and signals the server when you start to talk.

### Why a plugin monitor

The ways Claude Code 2.1.322 lets something outside the conversation start a
turn. "Wakes idle" means a turn starts with nothing typed; "mid-task" means the
message lands between two tool calls of a turn already running.

| Mechanism | Wakes idle | Mid-task | Starts by itself | The catch |
| --- | --- | --- | --- | --- |
| **Plugin monitor** | yes | yes | yes, with the session | none found: this is what DONNA uses |
| Monitor tool | yes | yes | no, the model must arm it | expires after 30 minutes at most, then needs re-arming |
| `asyncRewake` hook | yes | not tested | no, one long-poll per message | must be re-armed after every delivery; a hook timeout applies |
| Channel (MCP push) | yes | queued for the next turn | yes | research preview: a custom server needs `--dangerously-load-development-channels` on every launch |
| `/loop`, cron | only while idle | no | no | a model turn per tick even in silence, a minute of latency at best |
| MCP tool | no | no | no | a tool answers a call; it cannot start a turn |

The plugin monitor row was tested in real sessions: a line printed by the
monitor started the first turn of a session nobody had typed into, and a line
printed while the model was running a chain of commands arrived between the
third and fourth. The Monitor tool shares that delivery path. The other rows
are from the Claude Code documentation and were not exercised here.

So, to the question "can an MCP tool ping Claude every five seconds": a tool
cannot, a channel can but is not ready for daily use, and a monitor does the
same job with no flags.

## Install

### System requirements

| | Needed | For |
| --- | --- | --- |
| Mac | Apple silicon, macOS 14 or later | The prebuilt onnxruntime and PyTorch packages |
| Claude Code | A version with plugin monitors; developed on 2.1.322, in use on 2.1.358 | Delivering what is heard |
| [whisper.cpp](https://github.com/ggerganov/whisper.cpp) | `whisper-server` on `PATH` | Transcription |
| [uv](https://docs.astral.sh/uv/) | On `PATH` | Python and every Python package, in environments of their own |
| Xcode command line tools | `swiftc`, `git`, `python3` | Building the app and the on-screen pill; the light `ears` commands |
| Login keychain | Unlocked while installing | The certificate that signs the app |
| Microphone permission | For **DraftEARs**, asked for once | Listening |
| Disk | About 3 GB | See below |
| Network | First use only | Downloads from PyPI, GitHub and Hugging Face |

```sh
xcode-select --install
brew install whisper-cpp uv
```

No other Python need be installed: uv provides it (3.11 to 3.14 for the listener,
3.11 or 3.12 for the voice, which is as far as Kokoro goes). Disk use, all of it
filled on first use:

| What | Size |
| --- | --- |
| Speech model, `~/.donna/models` | 1.6 GB |
| Listener environment | 0.2 GB |
| Voice environment (PyTorch 2.16 or later, Kokoro), only for spoken replies | 1 GB |
| Kokoro model, only for spoken replies | 0.3 GB |

Optional: `ffmpeg`, to feed the listener recordings that are not 16 kHz mono WAV.
Working on the code also needs `gitleaks`, which the pre-commit hook runs, and
`ffmpeg` for the end-to-end tests: `brew install gitleaks ffmpeg`.

### Install a release

Into your user account (every project):

```sh
scripts/install.sh        # installs the tag that matches this checkout
```

To release new work and install it in one step, commit it and run:

```sh
scripts/release.sh 1.1.0  # bumps the version, tests, commits, tags v1.1.0, installs
```

The installed copy is cached by version, so new work reaches Claude Code only
under a new version number; `release.sh` is what gives it one. It changes
nothing outside this machine unless `--push` is given.

The script clones the plugin at that tag into Claude Code's plugin cache, so the
installed copy is a snapshot: editing or deleting this checkout does not change
it. It does this through a one-plugin marketplace it writes to
`~/.donna/marketplace` (`donna@donna-release`).

| To | Run |
| --- | --- |
| Upgrade or move to another tag | `scripts/install.sh --ref v1.0.1` |
| Install from a remote instead of this checkout | `scripts/install.sh --source git@github.com:you/DONNA.git --ref v1.0.0` |
| Build and install only the app, from this checkout as it is | `scripts/install.sh --app-only` |
| Remove it | `scripts/install.sh --uninstall` (transcripts, settings and models stay in `~/.donna`) |

Installed at user scope, donna opens the microphone in **every interactive
Claude Code session** on the machine. `ears pause` closes it until `ears resume`.

For development, load the working tree instead, without installing anything:

```sh
claude --plugin-dir /path/to/DONNA/plugin
```

Start a new session after installing: monitors are armed at session start.

The first session downloads the speech model (1.6 GB) into `~/.donna/models`.
`ears doctor` checks the installation.

### The app

The installer also builds **DraftEARs** and puts it in `/Applications`.
macOS grants the microphone to the app responsible for a process, so a listener
started from a terminal uses the terminal's permission. The app is started on
its own, runs the listeners, and holds the permission itself: it is listed under
its own name in System Settings > Privacy & Security > Microphone, and no
terminal needs access.

`ears listen` in a session connects to the app (`~/.donna/ears/run/app.sock`),
opening it if needed, and the app runs one listener per connection. When the
session, the connection or the app ends, the listener ends too, and the app exits
after a minute with nobody connected. `~/.donna/app-path` is what tells
`ears listen` to use the app; without it the listener runs in the terminal, as it
does for `ears listen --input-file ...`.

Opened from Finder, Spotlight or Login Items, the app stays running instead,
with an ear in the menu bar. Its menu lists the connected sessions, such as
`claude:41e17442 in EARs`, and says which one has the microphone, turns the
microphone off and on, has an **Open at Login** switch, shows the version, and
quits the app. Off closes the microphone for every session, as `ears pause`
does, and the icon becomes a crossed-out microphone; on opens it again for the
session that had it. The microphone still opens only for a session.

The app is signed with a self-signed certificate made on this Mac
(`scripts/sign-app.sh`), so an upgrade keeps the permission. Other Macs will not
trust it. `~/.donna/ears/app.log` records starts and stops, never what was said.

Claude runs `ears` through its Bash tool. To keep spoken replies from waiting
on a permission prompt, allow it once in your settings:
`"permissions": {"allow": ["Bash(ears *)"]}`.

Spoken replies cost nothing until they are used. The first `ears say` builds
the voice environment (PyTorch and Kokoro, about 1 GB, cached by uv) and
fetches the Kokoro model (310 MB) from Hugging Face. Replies fall back to the
macOS built-in voice until that has finished, and whenever Kokoro cannot start.

## Use

Talk. A couple of seconds after you stop, what you said arrives in the
conversation and Claude responds:

- **Said to Claude** (a question, a request, a correction): handled like a typed message.
- **Said near the microphone** (a call, a colleague): a short note of who said what
  and what was decided. No interruption, no work started.
- **Unintelligible**: one line saying so.

Speech can direct Claude but cannot authorise it. Anything destructive, hard to
undo or visible to other people still needs a typed go-ahead, because anyone
near the microphone, or a video playing, can produce a transcript line.

Say "talk back to me" or "answer out loud" and Claude also speaks its replies:
the gist in a sentence or three, with code, paths and lists left on screen.
"Text only" turns that off again. Set `speak` to have every session start
with it on.

| Command | Effect |
| --- | --- |
| `ears status` | what the listener is doing |
| `ears pause` | close the microphone; it stays closed, whoever holds it next, until `ears resume` |
| `ears mic off`, `ears mic on` | what the app's menu runs: the same switch, without moving the microphone to another session |
| `ears resume` | open the microphone for the session this runs in, taking it from another session if need be |
| `ears mode notes` | one digest a minute instead of a push at every pause (meetings, calls) |
| `ears mode live` | back to conversation |
| `ears voice on` / `ears voice off` | spoken replies for this session |
| `ears say "..."` | speak; this is what Claude runs to answer out loud |
| `ears voice stop` | cut off what is being said |
| `ears tail -n 20` | the last utterances heard |
| `ears since 15m` / `ears since 14:30` | everything heard since then |
| `ears doctor` | check the installation; `--mic-test` records three seconds |

`ears` is on Claude's PATH while the plugin is enabled, so asking "mute the mic"
or "what did we just say about the deploy?" works too. `/donna:ears pause` is
the same thing as a slash command.

### Key phrase

An utterance that is only the key phrase, "I love you 3000" unless you change
it, is not delivered to Claude and not written to the transcript. If
`wake_command` is set, the listener runs it:

```json
{
  "ears": {
    "wake_command": "/usr/bin/open https://example.com/"
  }
}
```

- The whole utterance has to be the phrase. Case, punctuation and the spelling
  of the number ("3,000", "three thousand") do not matter; "I love you" or "I
  love you 3000 times" are ordinary speech.
- The command line is split into words and run without a shell, so `~`,
  variables and pipes are not expanded. Use absolute paths. It starts in your
  home directory with the environment the listener was started in, `PATH`
  included, minus what is the listener's own or the session's: its Python
  environment (`VIRTUAL_ENV`, that environment's `bin` on `PATH`, `UV`,
  `UV_RUN_RECURSION_DEPTH`), `CLAUDECODE`, every `CLAUDE_*` and `EARS_*`
  variable, and `DONNA_EARS_STARTED`.
- It runs detached: its output is discarded, it keeps running after the session
  ends, and a repeat within `wake_cooldown_s` does not start it again. Claude
  is told that it ran, or that it failed, and never what was said.
- Only the session holding the microphone hears it, and only while it is
  listening: after `ears pause` nothing does.
- Anyone near the microphone, or a video playing, can say it. Configure only
  something you would not mind a stranger starting. With owner-only listening
  on, only speech that would be delivered counts.

### Settings

`~/.donna/config.json`, read when a session starts. Every key is optional, and
`EARS_<KEY>` in the environment overrides the file. An empty variable is
ignored, except `EARS_WAKE_PHRASE` and `EARS_WAKE_COMMAND`, where empty
switches the setting off.

```json
{
  "ears": {
    "device": "BRIO, MacBook",
    "language": "auto",
    "pause_s": 2.0
  }
}
```

| Key | Default | Meaning |
| --- | --- | --- |
| `device` | *(empty)* | Follow the macOS default input, including when it changes. Otherwise name fragments in order of preference |
| `indicator` | `on` | The on-screen "Mic on" pill (macOS). `on` shows it and reports when it cannot; `require` keeps the microphone closed unless it is showing; `off` disables it |
| `indicator_title` | `DraftEARs` | Name on the pill, which reads "<title> · mic on" |
| `mute_gesture` | `true` | A press on the AirPods stem mutes and unmutes. `false` leaves the press to other apps |
| `language` | `auto` | Whisper language code, or detect per utterance |
| `model` | `large-v3-turbo` | A whisper.cpp model name, or a path to a ggml file |
| `prompt` | *(empty)* | Vocabulary hint for Whisper (names, jargon) |
| `mode` | `live` | Mode a session starts in |
| `pause_s` | `2.0` | Live: silence that ends a batch |
| `min_interval_s` | `3.0` | Live: least time between two pushes |
| `max_wait_s` | `30.0` | Live: a monologue is delivered in chunks this long |
| `busy_events`, `busy_interval_s` | `5`, `15.0` | Live: after this many pushes in a minute, space them this far apart |
| `notes_interval_s` | `60.0` | Notes: length of one digest |
| `wake_phrase` | `I love you 3000` | The [key phrase](#key-phrase). An utterance that is only this is neither delivered nor stored; empty switches it off |
| `wake_command` | *(empty)* | Command line run when the key phrase is heard, without a shell. Empty runs nothing |
| `wake_cooldown_s` | `30.0` | Least time between two runs of `wake_command` |
| `vad_threshold`, `min_silence_ms`, `min_speech_ms`, `pre_roll_ms`, `max_utterance_s` | `0.5`, `700`, `250`, `300`, `28` | Voice activity detection |
| `speak` | `false` | Start sessions with spoken replies on |
| `voice` | `af_heart` | Kokoro voice. Its first letter is its language: `a` American and `b` British English, `p` Brazilian Portuguese, `e` Spanish, `f` French, `i` Italian. `ears say --voice pf_dora` picks one for a single reply |
| `voice_speed` | `1.0` | Speaking rate |
| `voice_engine` | `kokoro` | `say` uses the macOS built-in voice: nothing to download, less natural |
| `say_voice` | *(empty)* | macOS voice for the `say` engine and for the fallback; empty is the system voice |
| `voice_gate` | `auto` | Ignore the microphone while speaking: `auto` does unless the output is headphones, or force it `on` or `off` |
| `voice_barge_in` | `true` | Talking over a reply stops it |
| `voice_idle_s` | `1800` | The voice server exits after this long without a reply |

Japanese and Chinese Kokoro voices need extra packages that are not installed.

## Privacy

- Audio is processed in memory and never written to disk or sent anywhere.
  Whisper runs locally; its server listens on loopback only.
- Transcript **text** is kept in `~/.donna/ears/sessions/<session>.jsonl`,
  readable by you alone, and it becomes part of the conversation, which goes to
  Anthropic like anything you type. An utterance that is only the
  [key phrase](#key-phrase) is the exception: it is kept nowhere.
- The log (`~/.donna/ears/ears.log`) records timings and counts, never words.
- The microphone is open exactly as long as the listener process lives, and the
  listener cannot outlive its session: it stops on SIGTERM, when the Claude Code
  process disappears, when its output pipe closes, and five seconds after being
  asked to stop no matter what.
- On macOS a pill reading "DraftEARs · mic on" floats above every
  window, on every Space, for as long as the microphone is open. It goes up
  before the device is opened and comes down when it is closed (`ears pause`
  included). It is a separate small program held by a pipe from the listener,
  so it disappears with the listener however that ends. If it cannot be shown
  the session is told at once and `ears status` says so; with
  `"indicator": "require"` the microphone stays closed instead. It is compiled
  on first use and needs the Xcode command line tools (`ears doctor` checks).
  Drag it anywhere; it remembers.
- A press on the stem of AirPods (or the mute button of some Beats headphones)
  mutes, and the next one unmutes. macOS delivers the press only to an app that
  is recording, so a mute leaves the microphone open: what it hears is dropped
  before speech detection, and is not transcribed or stored. The pill turns grey
  and says "muted". `ears pause` and the app's menu close the microphone for
  real. A mute stays when the input changes to another device; the app's menu,
  `ears mic on` and `ears resume` undo it too. It needs macOS 14.
- One session holds the microphone at a time. The others wait in line: they
  load no speech model and open nothing. Headless runs (`claude -p`) never
  listen.
- `ears resume` gives the microphone to the session that runs it. The holder
  delivers what it has heard, closes the device, stops its speech server and
  goes to wait. A session without a listener cannot take the microphone. If
  the session that asked goes away, or `ears pause` withdraws the request,
  before the microphone has moved, the holder keeps it. It also keeps it, and
  withdraws the request, if the asking listener has not started to wait for it
  within 10 seconds.
- Before the microphone moves, `/bin/ps` has to confirm that the process the
  request names is still the listener that asked. While it cannot, no other
  session on this version opens the microphone: the holder keeps it as it is
  (a stream that is running goes on; one that is closed is not opened), and
  waiting sessions do not take it over. If no session holds it, one of those
  waiting keeps it closed, so that one still running 1.1.0, which knows nothing
  of the request, cannot take it either; `ears stop` in that session lets go.
  `ears resume` and `ears status` say so. Meanwhile the request stands, and
  `ears pause` or a new `ears resume` replaces it. The exception is a holder
  that had already begun to hand over: if the check has still not succeeded
  within 10 seconds, it withdraws the request and keeps the microphone.
- When the holder ends and nobody has asked, a waiting session takes over. If
  the microphone was paused it stays paused, closed, until `ears resume` is run
  somewhere, even when that is in a session started days later. `ears pause`
  also withdraws a resume that has not happened yet.
- A session that was already running an older donna (1.1.0) cannot hand the
  microphone over. `ears resume` says which session that is; restart it, or run
  `ears stop` in it. The session that asked is first in line, ahead of older
  listeners that try for the microphone every two seconds (a very short moment
  remains in which one of those can still win).
- Speech output is local as well. What is spoken is not logged. The voice
  server listens on loopback only and serves only callers holding the token in
  its state file, which you alone can read. It exits when the sessions that
  used it are gone, and after half an hour without a reply.

## Develop

```sh
uv run --with pytest pytest -q tests     # everything, about a minute
uv run --with pytest pytest -q tests --deselect tests/test_pipeline.py --deselect tests/test_keyphrase_e2e.py   # unit tests only, seconds
uvx ruff check plugin tests && uvx ruff format --check plugin tests
```

No test opens a microphone or makes a sound. The end-to-end tests synthesise
speech with `say`, play it from a file through the real listener process, and
check what comes out and how the process starts, shares the microphone,
restarts and dies. The voice server is tested with stand-ins for Kokoro and
for the loudspeaker. To do the same by hand:

```sh
say -o /tmp/hello.aiff "Hey Claude, what is the current git branch?"
plugin/bin/ears listen --input-file /tmp/hello.aiff --exit-at-eof
```

`EARS_INPUT_FILE=/path/to.wav claude --plugin-dir plugin` runs a whole session
against a recording instead of the microphone.

```
scripts/install.sh           install, upgrade or remove a tagged release
scripts/release.sh           bump the version, test, tag, then install
.claude-plugin/marketplace.json   development marketplace, loaded in place from this checkout
plugin/
  .claude-plugin/plugin.json   the version; keep in step with pyproject.toml (a test checks)
  monitors/monitors.json     the listener, as a monitor
  hooks/hooks.json           SessionStart: protocol for the model. SessionEnd: stop
  skills/ears/SKILL.md       /donna:ears
  bin/ears                   launcher; restarts a crashed listener
  lib/ears.py                entry point, with the dependency list uv installs
  lib/speak.py               entry point of the voice server (Kokoro, PyTorch)
  lib/donna_ears/
    listen.py                lifetime, capture loop, delivery
    voice.py                 `ears say`: client, speaking flag, macOS fallback
    voice_server.py          warm Kokoro model, playback, interruption
    segmenter.py             speech probability -> utterances
    stt.py                   whisper-server process and client
    textfilter.py            rejects Whisper's hallucinations
    keyphrase.py             matches the key phrase and runs its command
    batcher.py               when to push
    events.py                formatting and pacing within the harness's limits
    audio.py                 microphone and file sources
    indicator.py, .swift     the on-screen "mic on" pill and the guard around the microphone
    cli.py, config.py        commands, settings, state files
    lock.py                  one microphone holder, one voice server
    protocol.md              what the model is told at session start
tests/
```

Monitor limits the code is built around, read from Claude Code 2.1.322 and worth
re-checking after an upgrade: lines written within 200 ms merge into one
notification; a line is cut at 500 characters and a notification at 3000;
notifications are metered at a burst of 10 and one per 2 s after that, and
anything over is dropped; a plugin monitor is armed once per session and not
restarted if it exits.

## History

Everything tried before this, a wake-phrase daemon with a Stop-hook buffer, a
durable SQLite queue with leasing, an Agent SDK-owned session, a Kokoro MCP
server, and the research notes that went with them, is on the `DEPRECATED`
branch.
