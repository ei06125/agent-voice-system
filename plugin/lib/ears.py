#!/usr/bin/env -S uv run --quiet --script
# /// script
# requires-python = ">=3.11,<3.15"
# dependencies = [
#     "numpy>=1.26",
#     "onnxruntime>=1.18",
#     "pyobjc-framework-AVFoundation>=11 ; sys_platform == 'darwin'",
#     "silero-vad-notorch>=6.2",
#     "sounddevice>=0.5",
# ]
# ///
"""Entry point for donna ears.

Run through ``bin/ears``, which picks the interpreter: uv with the audio
dependencies above for ``listen`` and ``doctor``, a bare ``python3`` for
everything else.
"""

import os
import sys

# The very first action, before any of the listener's code is imported: tell
# bin/ears that the listener has started. From here on stderr may carry what
# was said (a traceback, a library's diagnostics), so the launcher stops
# copying it into ears.log. If the marker cannot be written, stop rather than
# run without the boundary.
_started = os.environ.pop("DONNA_EARS_STARTED", "")
if _started:
    try:
        os.close(os.open(_started, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))
    except OSError as error:
        sys.exit(f"ears: cannot record that the listener started ({error.strerror})")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from donna_ears.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
