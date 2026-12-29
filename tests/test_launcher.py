"""bin/ears runs the listener under uv. When uv itself fails (it cannot
resolve the dependencies, say), Python never starts and the listener's own
logger never runs, so the launcher has to put uv's error in ears.log: that
log should be enough to diagnose a deaf session (issue #4). Once the listener
has started, its stderr may carry what was said, so none of it may reach the
log (CLAUDE.md)."""

import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
LAUNCHER = REPO / "plugin" / "bin" / "ears"

ENTRY_POINT = REPO / "plugin" / "lib" / "ears.py"
SECRET = "SECRET-SPOKEN-WORDS turn off the alarm"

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


def stand_in_listener(tmp_path: Path, cli_body: str) -> Path:
    """The real entry point next to a stand-in donna_ears package, so a test
    can see what lib/ears.py does before any of the listener's code runs."""
    lib = tmp_path / "lib"
    (lib / "donna_ears").mkdir(parents=True)
    shutil.copy2(ENTRY_POINT, lib / "ears.py")
    (lib / "donna_ears" / "__init__.py").write_text("")
    (lib / "donna_ears" / "cli.py").write_text(cli_body)
    return lib / "ears.py"


def test_a_uv_failure_is_written_to_the_log(tmp_path):
    stand_in = f"cat >&2 <<'EOF'\n{UV_ERROR}\nEOF\nexit 1\n"
    result, log = run_listen_with_stand_in_uv(tmp_path, stand_in)
    assert "listener exited with status 1 before starting" in log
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
    subprocess.run([str(LAUNCHER), "listen"], env=env, capture_output=True, timeout=30, umask=0o022)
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
    log = (home / "ears" / "ears.log").read_text().splitlines()
    for tag in ("A", "B"):
        # Each copied line names its launcher, even if the two interleave.
        prefix = f"    [{launchers[tag].pid}] "
        assert f"{prefix}{tag} first" in log and f"{prefix}{tag} second" in log
    assert not list((home / "ears" / "run").glob("*.stderr"))


def test_stderr_from_a_started_listener_never_reaches_the_log(tmp_path):
    """Hypothesis from review: anything the listener's Python process writes
    to stderr (a traceback quoting a transcript, say) is copied into ears.log.
    The run goes through the real lib/ears.py, so the boundary under test is
    the one the listener uses."""
    seen = tmp_path / "seen"
    script = stand_in_listener(
        tmp_path,
        "import os, sys\n"
        "def main():\n"
        "    run = os.path.join(os.environ['DONNA_HOME'], 'ears', 'run')\n"
        f"    with open({str(seen)!r}, 'w') as seen:\n"
        "        for name in os.listdir(run):\n"
        "            mode = os.stat(os.path.join(run, name)).st_mode & 0o777\n"
        "            seen.write(f'{name} {mode:o}\\n')\n"
        f"    sys.stderr.write({SECRET!r} + '\\n')\n"
        "    raise RuntimeError(" + repr(SECRET) + ")\n",
    )
    stand_in = f'exec {shlex.quote(sys.executable)} {shlex.quote(str(script))} "${{@:5}}"\n'
    result, log = run_listen_with_stand_in_uv(tmp_path, stand_in)
    assert result.returncode == 0  # the owning session is gone
    assert "listener started, then exited with status 1" in log
    assert "SECRET" not in log
    # Still forwarded to the monitor's stderr, which is not persisted.
    assert SECRET in result.stderr
    assert result.stdout == ""
    # The marker was in the launcher's run directory while the listener ran.
    assert any(
        line.startswith("listener-") and line.endswith(".started 600")
        for line in seen.read_text().splitlines()
    ), seen.read_text()
    run = tmp_path / "donna" / "ears" / "run"
    assert not list(run.glob("*.started")) and not list(run.glob("*.stderr"))


def test_the_start_marker_comes_before_any_listener_code(tmp_path):
    marker = tmp_path / "started"
    imported = tmp_path / "imported"
    script = stand_in_listener(
        tmp_path,
        f"open({str(imported)!r}, 'w').close()\nraise ImportError('listener code ran')\n",
    )
    env = {k: v for k, v in os.environ.items() if not k.startswith("EARS_")}
    env["DONNA_EARS_STARTED"] = str(marker)
    result = subprocess.run(
        [sys.executable, str(script), "listen"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        umask=0o022,
    )
    assert result.returncode != 0 and "listener code ran" in result.stderr
    assert marker.exists() and imported.exists()
    assert marker.stat().st_mode & 0o077 == 0

    # Without a place to write the marker, the listener does not run at all.
    imported.unlink()
    env["DONNA_EARS_STARTED"] = str(tmp_path / "missing" / "started")
    result = subprocess.run(
        [sys.executable, str(script), "listen"],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 1
    assert "cannot record that the listener started" in result.stderr
    assert not imported.exists()


# ----------------------------------------------------------------------------
def test_no_listener_is_started_again_once_its_app_is_gone(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    runs = tmp_path / "runs"
    uv = bin_dir / "uv"
    uv.write_text(f"#!/bin/bash\necho run >>{runs}\nexit 1\n")
    uv.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("EARS_")}
    env.update(
        PATH=f"{bin_dir}:{env['PATH']}",
        DONNA_HOME=str(tmp_path / "donna"),
        CLAUDE_PID=str(os.getpid()),  # the session lives on
        DONNA_APP_PID=str(dead_pid()),
    )
    result = subprocess.run([str(LAUNCHER), "listen"], env=env, capture_output=True, timeout=30)
    assert result.returncode == 0
    assert runs.read_text().count("run") == 1
