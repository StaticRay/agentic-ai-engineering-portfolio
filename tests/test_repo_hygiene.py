"""Repository-level guarantees that should never regress."""

from __future__ import annotations

import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def gitignore_lines():
    return {line.strip() for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()}


def test_secrets_and_private_material_are_git_ignored():
    ignored = gitignore_lines()
    for entry in (".env", ".env.*", "internal/", "runs/", ".claude/", "CLAUDE.md"):
        assert entry in ignored, entry
    assert "!.env.example" in ignored


def test_env_example_contains_no_values_for_secrets():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    for line in text.splitlines():
        name, sep, value = line.partition("=")
        if sep and not line.lstrip().startswith("#"):
            sensitive = any(word in name.upper() for word in ("KEY", "TOKEN", "SECRET", "PASSWORD"))
            assert not (sensitive and value.strip()), name
    assert "PORTFOLIO_LLM_MODE=mock" in text


def test_package_metadata():
    meta = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    assert meta["requires-python"] == ">=3.11"
    assert meta["license"] == {"text": "MIT"}
    # The mock path must not depend on any vendor SDK.
    assert not any(dep.startswith(("anthropic", "openai")) for dep in meta["dependencies"])


def test_license_is_mit():
    assert (ROOT / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")
