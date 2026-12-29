"""scripts/install.sh, run on a copy of itself with stand-ins for everything it
calls: nothing is built, signed, installed or opened."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("git"), reason="needs macOS and git"
)


# ----------------------------------------------------------------------------
def program(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/bash\n" + body)
    path.chmod(0o755)


# ----------------------------------------------------------------------------
def release(tmp_path: Path, journal: Path) -> Path:
    """A tagged checkout holding the real installer and stand-in build scripts."""
    repo = tmp_path / "repo"
    version = repo / "plugin" / "lib" / "donna_ears" / "__init__.py"
    version.parent.mkdir(parents=True)
    version.write_text('__version__ = "9.9.9"\n')
    program(repo / "scripts" / "sign-app.sh", f"echo sign >>'{journal}'\n")
    program(
        repo / "scripts" / "build-app.sh",
        f"echo build >>'{journal}'\nmkdir -p \"$2/DraftEARs.app/Contents\"\n",
    )
    shutil.copy2(REPO / "scripts" / "install.sh", repo / "scripts" / "install.sh")
    git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    git += [
        "-c",
        "commit.gpgsign=false",
        "-c",
        "tag.gpgsign=false",
        "-c",
        "core.hooksPath=/dev/null",
    ]
    for command in (["init", "-q"], ["add", "."], ["commit", "-qm", "r"], ["tag", "v9.9.9"]):
        subprocess.run(git + command, check=True, capture_output=True)
    return repo


# ----------------------------------------------------------------------------
def install(tmp_path: Path, *argv: str, compiler: bool = True) -> tuple:
    """Run the installer under the default umask."""
    journal = tmp_path / "journal"
    journal.touch()
    repo = release(tmp_path, journal)
    bin_dir = tmp_path / "bin"
    for name in ("claude", "uv", "whisper-server", "swiftc"):
        program(bin_dir / name, "exit 0\n")
    program(bin_dir / "xcode-select", f"exit {0 if compiler else 1}\n")
    home = tmp_path / "donna"
    applications = tmp_path / "Applications"
    applications.mkdir()
    result = subprocess.run(
        ["bash", "-c", 'umask 022 && exec "$0" "$@"', str(repo / "scripts" / "install.sh"),
         "--applications", str(applications), "--no-open", *argv],
        env={**os.environ, "DONNA_HOME": str(home), "PATH": f"{bin_dir}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
    )  # fmt: skip
    return result, home, journal.read_text().split()


# ----------------------------------------------------------------------------
@pytest.mark.parametrize("argv", [[], ["--app-only"]], ids=["release", "app-only"])
def test_a_fresh_donna_home_is_private(tmp_path, argv):
    result, home, _ = install(tmp_path, *argv)
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert stat.S_IMODE((home / "app-path").stat().st_mode) == 0o600


# ----------------------------------------------------------------------------
@pytest.mark.parametrize("argv", [[], ["--app-only"]], ids=["release", "app-only"])
def test_without_a_compiler_nothing_is_signed_or_built(tmp_path, argv):
    result, home, done = install(tmp_path, *argv, compiler=False)
    assert result.returncode != 0 and "Swift compiler" in result.stderr
    assert done == []
    assert not (home / "app-path").exists()
