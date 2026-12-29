"""Checkout portability: every platform must check out the same LF text files.

``docs/demo-output.md`` is compared with a fresh demo run byte for byte, so a checkout that
converts it to CRLF (Git for Windows ships ``core.autocrlf=true`` in its system config) would
break that check. The repository-root ``.gitattributes`` prevents this.

The first test reads the source tree only. The others need the ``git`` command. They build a
throwaway repository from this source tree in a temporary directory and never use the
repository's own ``.git``, so they also run from an exported snapshot. Each Git call ignores the
user's and the system's Git configuration and sets ``core.autocrlf`` explicitly.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PAGE = "docs/demo-output.md"
COPIED = (".gitattributes", PAGE, "scripts/demo_output.py")

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")


def test_gitattributes_enforces_lf_for_all_text_files():
    lines = (ROOT / ".gitattributes").read_bytes().decode("utf-8").splitlines()
    rules = [line for line in lines if line.strip() and not line.lstrip().startswith("#")]
    assert rules == ["* text=auto eol=lf"]


def _git(tmp_path: Path, *args: str, cwd: Path) -> str:
    empty = tmp_path / "empty-gitconfig"
    empty.touch()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(empty), "GIT_CONFIG_NOSYSTEM": "1"}
    result = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return result.stdout


def _autocrlf_clone(tmp_path: Path, files: tuple[str, ...]) -> Path:
    """Commit ``files`` from this source tree, then clone with ``core.autocrlf=true``."""
    source = tmp_path / "source"
    for name in files:
        target = source / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes((ROOT / name).read_bytes())
    _git(tmp_path, "init", "-q", cwd=source)
    _git(tmp_path, "-c", "core.autocrlf=false", "add", "--", *files, cwd=source)
    _git(tmp_path, "-c", "user.name=portability-test", "-c", "user.email=portability-test",
         "-c", "commit.gpgsign=false", "commit", "-q", "-m", "snapshot", cwd=source)
    clone = tmp_path / "clone"
    _git(tmp_path, "-c", "core.autocrlf=true", "clone", "-q", "-c", "core.autocrlf=true",
         str(source), str(clone), cwd=tmp_path)
    assert _git(tmp_path, "config", "core.autocrlf", cwd=clone).strip() == "true"
    return clone


def _demo_check(clone: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "scripts/demo_output.py", "--check"], cwd=clone,
        capture_output=True, text=True,
    )


@needs_git
def test_effective_attributes_enforce_lf_for_the_demo_page(tmp_path):
    clone = _autocrlf_clone(tmp_path, COPIED)
    out = _git(tmp_path, "check-attr", "text", "eol", "--", PAGE, cwd=clone)
    assert out.splitlines() == [f"{PAGE}: text: auto", f"{PAGE}: eol: lf"]


@needs_git
def test_autocrlf_checkout_keeps_lf_and_the_exact_demo_check_passes(tmp_path):
    clone = _autocrlf_clone(tmp_path, COPIED)
    page = (clone / PAGE).read_bytes()
    assert b"\r" not in page
    assert page == (ROOT / PAGE).read_bytes()
    result = _demo_check(clone)
    assert result.returncode == 0, result.stdout + result.stderr


@needs_git
def test_without_the_policy_an_autocrlf_checkout_breaks_the_exact_check(tmp_path):
    # Control: shows the two tests above can detect the defect the policy prevents.
    clone = _autocrlf_clone(tmp_path, tuple(f for f in COPIED if f != ".gitattributes"))
    assert b"\r\n" in (clone / PAGE).read_bytes()
    assert _demo_check(clone).returncode == 1
