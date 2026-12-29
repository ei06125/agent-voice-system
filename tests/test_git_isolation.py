"""A commit hook's git variables must not reach the tests (conftest.py)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]

PROBE = """
import os

def test_probe():
    assert not {"GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"} & set(os.environ)
"""


# ----------------------------------------------------------------------------
@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_the_hooks_git_variables_do_not_reach_a_test(tmp_path):
    """A session of its own, in a temporary folder, with this conftest.py. The
    variables name nothing that exists, so no repository can be touched."""
    shutil.copy2(REPO / "tests" / "conftest.py", tmp_path / "conftest.py")
    (tmp_path / "test_probe.py").write_text(PROBE)
    env = dict(os.environ, PYTHONPATH=str(REPO / "plugin" / "lib"))
    for name in ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE"):
        env[name] = str(tmp_path / "nowhere" / name)
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir", ".", "."],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
