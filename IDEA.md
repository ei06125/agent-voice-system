# Idea: a floating "Mic on" widget

## Request

> Can we add a floating widget to MacOS when the ears plugin is listening?
> I don't want to be heard without knowing the mic is on

Added by voice while it was being built: the widget should always be on top,
and as transparent as it can be; then larger; then titled "Agent Voice System".

## Answer

Yes, and it is built. While the listener has the microphone open, a small pill
reading "Agent Voice System · mic on" with a pulsing red dot floats on screen. It is hidden
whenever the microphone is closed, `ears pause` included.

**What makes it trustworthy rather than decorative**

The requirement is an invariant, not a window: *microphone open => pill visible*,
and the reverse. So the design is about the failure cases.

- The pill is a tiny native program (`plugin/lib/donna_ears/indicator.swift`),
  started by the listener and held by a pipe. It starts hidden and can only be
  shown by the listener.
- `indicator.GuardedSource` wraps the microphone. The pill goes up *before* the
  device is opened and comes down *after* it is closed, on every path (pause,
  device change, stalled audio, failed open), without the capture loop having to
  remember.
- The widget answers each command, so "shown" means the window was really put on
  screen, not that a line was written to a pipe.
- It exits when the pipe closes or its parent changes. That needs no teardown
  code, so it holds however the listener dies: SIGTERM, a crash, `os._exit`,
  SIGKILL. The pill cannot stay up over a closed microphone.
- Every 2 s while the microphone is open the listener checks the pill is alive
  and brings it back if not.
- If it cannot be shown (no Swift compiler, no window server), the session is
  told at once ("the microphone is OPEN WITHOUT IT"), and `ears status` and
  `ears doctor` say so.

**Always on top, as transparent as possible**

- Window level above everything, menus and full-screen apps included; on every
  Space; stays when another app is active; no Dock icon; never takes focus.
- No blur and no shadow: a 22 % black tint, white text with a thin outline so it
  reads over light windows, and only the red dot at full strength.
- 40 pt tall with 17 pt text, sized up on request.
- Draggable; the position is remembered.
- The title is the `indicator_title` setting; "· mic on" always follows it, so
  the pill never stops saying what it means.

**Setting** (`~/.donna/config.json`, `ears.indicator`, or `EARS_INDICATOR`)

| Value | Behaviour |
| --- | --- |
| `on` (default) | Show the pill; if it cannot be shown, open the microphone anyway and say so loudly |
| `require` | No pill, no microphone: the device stays closed until the pill can be shown |
| `off` | No pill |

Given the request, `require` is the setting that matches it exactly. It is not
the default because a machine without the Xcode command line tools would then
stop listening after an upgrade (it would say why, but it would not hear).

**Costs and limits**

- Compiled on first use with `swiftc` (about 6 s, once per version, overlapping
  the speech model loading), cached in `~/.donna/ears/bin`. Needs the Xcode
  command line tools.
- macOS only; elsewhere the setting is ignored.
- `ears doctor --mic-test` records for 3 s without the pill: it is an explicit,
  user-requested test and does not go through the listener.
- A running session keeps its old listener, and installed sessions run a cached
  copy of the plugin (`~/.claude/plugins/cache/...`), not this checkout. The
  pill appears with `claude --plugin-dir plugin`, or after the change is
  released and the plugin updated.
- It appears on one screen (the one with keyboard focus when the microphone
  opens, or where it was last dragged), not on every display.
- Maximum transparency costs noticeability: the red dot is the only strong
  element.
- The pill is visible in screen shares and screenshots.

**Verified**

- Unit tests with a stand-in widget; the real program's exit on pipe close and
  on a killed parent; the real build, show, hide and cache with a pretend
  microphone (window confirmed on screen at the top level, gone after close).
- Not yet run: a real listener with a real microphone and the pill together.
  That needs a new session.

**Open ideas**

- Click the pill to pause; a grey "paused" state instead of hiding.
- A setting for opacity and corner.
- Show standby ("another session holds the microphone") in the other session.
