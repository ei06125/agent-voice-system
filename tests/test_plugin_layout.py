"""The plugin is mostly wiring. These tests pin the wiring that would fail
silently: a monitor that never starts, a hook that kills the microphone on
/clear, a listener that runs with different dependencies than the tests."""

import json
import os
import re
import tomllib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLUGIN = REPO / "plugin"


def load(relative):
    return json.loads((REPO / relative).read_text())


def test_the_marketplace_lists_the_plugin_by_relative_path():
    # The development marketplace: added from this directory it is loaded in
    # place. Releases are installed by scripts/install.sh, which clones a tag.
    market = load(".claude-plugin/marketplace.json")
    (entry,) = market["plugins"]
    assert entry["source"] == "./plugin"
    assert entry["name"] == load("plugin/.claude-plugin/plugin.json")["name"] == "donna"


def test_the_monitor_runs_the_listener_from_the_plugin_root():
    (monitor,) = load("plugin/monitors/monitors.json")
    assert monitor["name"] == "ears"
    assert monitor["command"] == '"${CLAUDE_PLUGIN_ROOT}"/bin/ears listen'
    assert monitor.get("when", "always") == "always"
    assert "${user_config" not in monitor["command"]  # Claude Code refuses those
    assert set(monitor) <= {"name", "command", "description", "when"}  # strict schema


def test_the_launcher_and_entry_point_are_executable():
    assert os.access(PLUGIN / "bin" / "ears", os.X_OK)
    assert (PLUGIN / "lib" / "ears.py").exists()


def hook_commands(event):
    hooks = load("plugin/hooks/hooks.json")["hooks"]
    return [(group.get("matcher"), hook) for group in hooks[event] for hook in group["hooks"]]


def test_session_start_injects_the_protocol_on_every_kind_of_start():
    ((matcher, hook),) = hook_commands("SessionStart")
    # No matcher: startup, resume, clear and compact all need the protocol again.
    assert matcher is None
    assert hook["command"] == '"${CLAUDE_PLUGIN_ROOT}"/bin/ears context'


def test_session_end_stops_the_listener_only_when_the_process_is_really_exiting():
    ((matcher, hook),) = hook_commands("SessionEnd")
    reasons = set(matcher.split("|"))
    # /clear and an in-app /resume end a conversation but not the process. The
    # monitor is armed once per process, so stopping it there would leave the
    # rest of the session deaf.
    assert reasons == {"logout", "prompt_input_exit", "other"}
    assert hook["command"].endswith("/bin/ears stop --quiet")
    assert hook["timeout"] <= 2  # SessionEnd hooks get about 1.5 s


def test_the_listener_runs_with_the_dependencies_the_tests_run_with():
    script = (PLUGIN / "lib" / "ears.py").read_text()
    block = re.search(r"^# /// script\n(.*?)^# ///$", script, re.S | re.M).group(1)
    inline = tomllib.loads("\n".join(line[2:] for line in block.splitlines()))
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    assert sorted(inline["dependencies"]) == sorted(project["dependencies"])
    assert inline["requires-python"] == project["requires-python"]


def python_is_allowed(requires_python, version):
    """Enough of PEP 440 for the plain `>=X.Y,<X.Y` bounds used here."""
    import operator

    compare = {">=": operator.ge, ">": operator.gt, "<=": operator.le, "<": operator.lt}
    wanted = tuple(int(part) for part in version.split("."))
    for clause in requires_python.split(","):
        op, bound = re.fullmatch(r"\s*(>=|>|<=|<)\s*([\d.]+)\s*", clause).groups()
        if not compare[op](wanted, tuple(int(part) for part in bound.split("."))):
            return False
    return True


def test_the_listener_never_picks_a_python_onnxruntime_has_no_wheels_for():
    """uv picks the default python3 when the header allows it. onnxruntime
    ships wheels for a new CPython months after its release, and until then
    the listener cannot even resolve its dependencies: after Homebrew moved
    python3 to 3.15 it crash-looped and left the session deaf (issue #4).
    The cap makes uv choose another installed Python. Raise it once
    onnxruntime publishes wheels for the next version."""
    script = (PLUGIN / "lib" / "ears.py").read_text()
    block = re.search(r"^# /// script\n(.*?)^# ///$", script, re.S | re.M).group(1)
    allowed = tomllib.loads("\n".join(line[2:] for line in block.splitlines()))["requires-python"]
    for supported in ("3.11", "3.12", "3.13", "3.14"):
        assert python_is_allowed(allowed, supported), supported
    assert not python_is_allowed(allowed, "3.15")  # onnxruntime has no cp315 wheels


def inline_dependencies(script):
    text = (PLUGIN / "lib" / script).read_text()
    block = re.search(r"^# /// script\n(.*?)^# ///$", text, re.S | re.M).group(1)
    inline = tomllib.loads("\n".join(line[2:] for line in block.splitlines()))
    return {re.split(r"[ @<>=~!\[]", item, maxsplit=1)[0] for item in inline["dependencies"]}


def test_the_voice_server_has_its_own_heavier_environment():
    """Kokoro brings PyTorch with it. The listener must not have to wait for
    that at session start, and the test suite must not need it at all."""
    voice = inline_dependencies("speak.py")
    assert {"kokoro", "sounddevice", "numpy"} <= voice
    # Without the spaCy model in the list, Kokoro's text front end tries to
    # `pip install` it at run time, and a uv environment has no pip.
    assert "en-core-web-sm" in voice
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]
    assert "kokoro" not in inline_dependencies("ears.py")
    assert not any(item.startswith(("kokoro", "torch")) for item in project["dependencies"])


def test_light_commands_import_nothing_outside_the_standard_library():
    """status, pause, say, the hooks: they must start under a bare python3."""
    heavy = re.compile(
        r"^(?:import|from)\s+(numpy|sounddevice|silero_vad_notorch|onnxruntime|torch|kokoro)\b"
    )
    for module in sorted((PLUGIN / "lib" / "donna_ears").glob("*.py")):
        for number, line in enumerate(module.read_text().splitlines(), 1):
            assert not heavy.match(line), (
                f"{module.name}:{number} imports an audio dependency at module level"
            )


def test_every_place_that_states_the_version_states_the_same_one():
    project = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    manifest = load("plugin/.claude-plugin/plugin.json")["version"]
    code = re.search(
        r'^__version__ = "(.+)"$', (PLUGIN / "lib/donna_ears/__init__.py").read_text(), re.M
    ).group(1)
    lock = tomllib.loads((REPO / "uv.lock").read_text())
    (own,) = [p for p in lock["package"] if p["name"] == "donna"]
    assert project == manifest == code == own["version"]
    assert re.fullmatch(r"\d+\.\d+\.\d+", manifest)  # a tag is v<this>


def test_the_plugin_directory_is_all_an_installed_copy_gets():
    """An install clones the plugin directory alone into Claude Code's cache.
    Anything reached outside it works here and fails there."""
    for path in PLUGIN.rglob("*"):
        if "__pycache__" in path.parts:
            continue
        assert not path.is_symlink(), f"{path.relative_to(REPO)} is a symlink"
        if path.is_file():
            assert "../" not in path.read_text(errors="ignore"), (
                f"{path.relative_to(REPO)} reaches out of the plugin directory"
            )


def test_the_installer_parses_and_documents_itself():
    import subprocess

    script = REPO / "scripts" / "install.sh"
    assert os.access(script, os.X_OK)
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    help_text = subprocess.run(
        [str(script), "--help"], capture_output=True, text=True, check=True
    ).stdout
    assert "--ref" in help_text and "--uninstall" in help_text


def test_the_release_script_parses_documents_itself_and_refuses_nonsense():
    import subprocess

    script = REPO / "scripts" / "release.sh"
    assert os.access(script, os.X_OK)
    assert subprocess.run(["bash", "-n", str(script)]).returncode == 0
    help_text = subprocess.run(
        [str(script), "--help"], capture_output=True, text=True, check=True
    ).stdout
    assert "--no-install" in help_text and "--push" in help_text
    for arguments in ([], ["one.two"], ["--frobnicate"]):  # all stop before touching anything
        refused = subprocess.run([str(script), *arguments], capture_output=True, text=True)
        assert refused.returncode == 1 and refused.stderr.startswith("release:")
