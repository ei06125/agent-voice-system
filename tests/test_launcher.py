"""bin/ears runs the listener under uv. When uv itself fails (it cannot
resolve the dependencies, say), Python never starts and the listener's own
logger never runs, so the launcher has to put uv's error in ears.log: that
log should be enough to diagnose a deaf session (issue #4)."""

import os
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / "plugin" / "bin" / "ears"

UV_ERROR = (
    "error: No solution found when resolving script dependencies\n"
    "  cause: Because onnxruntime>=1.18.0 has no wheels with a matching Python ABI tag"
)


def dead_pid() -> int:
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def run_listen_with_stand_in_uv(tmp_path: Path, uv_body: str) -> tuple:
    """Run `ears listen` with a stand-in uv first on PATH. The owning session
    is already gone, so the supervisor stops after the first exit instead of
    retrying."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text("#!/bin/bash\n" + uv_body)
    uv.chmod(0o755)
    home = tmp_path / "donna"
    env = {k: v for k, v in os.environ.items() if not k.startswith("EARS_")}
    env.update(PATH=f"{bin_dir}:{env['PATH']}", DONNA_HOME=str(home), CLAUDE_PID=str(dead_pid()))
    result = subprocess.run(
        [str(LAUNCHER), "listen"], env=env, capture_output=True, text=True, timeout=30
    )
    log = home / "ears" / "ears.log"
    return result, (log.read_text() if log.exists() else "")


def test_a_uv_failure_is_written_to_the_log(tmp_path):
    stand_in = f"cat >&2 <<'EOF'\n{UV_ERROR}\nEOF\nexit 1\n"
    result, log = run_listen_with_stand_in_uv(tmp_path, stand_in)
    assert "listener exited with status 1" in log
    assert "No solution found when resolving script dependencies" in log
    assert "no wheels with a matching Python ABI tag" in log
    # Still on stderr as before, and never on stdout, which wakes the model.
    assert "No solution found" in result.stderr
    assert result.stdout == ""


def test_a_clean_exit_adds_nothing_to_the_log(tmp_path):
    result, log = run_listen_with_stand_in_uv(tmp_path, "echo 'a warning' >&2\nexit 0\n")
    assert result.returncode == 0
    assert log == ""
    assert "a warning" in result.stderr


def test_a_fresh_state_tree_is_private_from_the_first_launch(tmp_path):
    """The launcher writes its state before Python's config.ensure_dirs()
    runs, and ensure_dirs() does not tighten directories that already exist,
    so the launcher must create them as privately as ensure_dirs() would."""
    home = tmp_path / "fresh-donna"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text("#!/bin/bash\necho 'uv failed' >&2\nexit 1\n")
    uv.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("EARS_")}
    env.update(PATH=f"{bin_dir}:{env['PATH']}", DONNA_HOME=str(home), CLAUDE_PID=str(dead_pid()))
    subprocess.run(
        [str(LAUNCHER), "listen"], env=env, capture_output=True, timeout=30, umask=0o022
    )
    log = home / "ears" / "ears.log"
    assert "uv failed" in log.read_text()
    for path in (home, home / "ears", home / "ears" / "run", log):
        assert path.stat().st_mode & 0o077 == 0, f"{path} is {oct(path.stat().st_mode)}"


def test_concurrent_launchers_keep_their_own_stderr(tmp_path):
    """Several sessions run `ears listen` against one DONNA_HOME. Each
    launcher's captured stderr is its own, and is gone once it exits."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gate = tmp_path / "gate"
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/bash\n"
        'echo "$TAG first" >&2\n'
        ': >"$READY"\n'
        f'while [ ! -e "{gate}" ]; do sleep 0.05; done\n'
        'echo "$TAG second" >&2\n'
        "exit 1\n"
    )
    uv.chmod(0o755)
    home = Path(os.environ["DONNA_HOME"])
    env = {k: v for k, v in os.environ.items() if not k.startswith("EARS_")}
    env.update(PATH=f"{bin_dir}:{env['PATH']}", CLAUDE_PID=str(dead_pid()))

    def wait_for(path: Path) -> None:
        deadline = time.monotonic() + 20
        while not path.exists():
            assert time.monotonic() < deadline, f"{path} never appeared"
            time.sleep(0.05)

    launchers = {}
    for tag in ("A", "B"):
        ready = tmp_path / f"ready-{tag}"
        launchers[tag] = subprocess.Popen(
            [str(LAUNCHER), "listen"],
            env={**env, "TAG": tag, "READY": str(ready)},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        wait_for(ready)
    gate.touch()
    outputs = {tag: process.communicate(timeout=30) for tag, process in launchers.items()}

    for tag, other in (("A", "B"), ("B", "A")):
        stdout, stderr = outputs[tag]
        assert stdout == ""
        assert f"{tag} first" in stderr and f"{tag} second" in stderr
        assert other not in stderr
        assert "\0" not in stderr
    log = (home / "ears" / "ears.log").read_text()
    for tag in ("A", "B"):
        assert f"{tag} first" in log and f"{tag} second" in log
    assert not list((home / "ears" / "run").glob("*.stderr"))
