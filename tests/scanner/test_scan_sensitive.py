"""The scanner must catch representative synthetic secrets and ignore safe text.

Secrets are assembled at runtime so that this file never contains a literal
credential. Otherwise the scanner and GitHub push protection would flag the
test suite itself.
"""

from __future__ import annotations

import subprocess

import pytest
import scan_sensitive as scanner

A30 = "A1b2C3d4E5" * 3  # 30 chars of synthetic key material

SYNTHETIC_SECRETS = {
    "anthropic-api-key": "sk-" + "ant-api03-" + A30,
    "openai-api-key": "sk-" + "proj-" + A30 + "xyz12",
    "github-token": "gh" + "p_" + "Z" * 36,
    "aws-access-key-id": "AK" + "IA" + "ABCDEFGHIJKLMNOP",
    "slack-token": "xo" + "xb-" + "123456789012-abcdef",
    "telegram-bot-token": "123456789:" + "A" * 35,
    "private-key-block": "-----BEGIN " + "RSA PRIVATE KEY-----",
    "secret-assignment": "api_key = '" + "q" * 20 + "'",
    "windows-home-path": "C:" + "\\Users\\" + "jdoe\\project",
    "posix-home-path": "/ho" + "me/" + "jdoe/project",
    "email-address": "jane.doe" + "@" + "mailbox.test.io",
    "ethereum-address": "0x" + "ab12" * 10,
}


@pytest.mark.parametrize(("rule", "secret"), sorted(SYNTHETIC_SECRETS.items()))
def test_detects_each_synthetic_secret(rule, secret):
    findings = scanner.scan_text(f"some text {secret} more text", "sample.txt")
    assert rule in {f.rule for f in findings}


@pytest.mark.parametrize(
    "safe",
    [
        "Contact via https://github.com/StaticRay",
        "commit email 143282763+StaticRay" + "@users.noreply.github.com",
        "Co-Authored-By: Claude <noreply" + "@anthropic.com>",
        "send to support" + "@example.com",
        "C:" + "\\Users\\<name>\\dev",
        "/ho" + "me/runner/work",
        "max_tokens = 1024",
        "sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
        "ENV_MODE = \"PORTFOLIO_LLM_MODE\"",
    ],
)
def test_ignores_safe_text(safe):
    assert scanner.scan_text(safe, "safe.txt") == []


def test_findings_are_redacted():
    secret = SYNTHETIC_SECRETS["anthropic-api-key"]
    (finding,) = [f for f in scanner.scan_text(secret, "x") if f.rule == "anthropic-api-key"]
    assert secret not in finding.render()
    assert "***" in finding.excerpt


def test_private_terms_are_case_insensitive_and_named_anonymously():
    rules = scanner.build_term_rules(["Project-Nightjar"])
    findings = scanner.scan_text("notes about project-nightjar", "x", rules)
    assert [f.rule for f in findings] == ["private-term-1"]
    assert "nightjar" not in findings[0].rule


def test_short_denylist_terms_are_rejected():
    with pytest.raises(ValueError):
        scanner.build_term_rules(["abc"])


def test_denylist_file_loaded_and_account_name_skipped_in_ci(tmp_path):
    denylist = tmp_path / "denylist.txt"
    denylist.write_text("# comment\nProject-Nightjar\n\n", encoding="utf-8")
    terms = scanner.load_private_terms({"CI": "true", scanner.DENYLIST_ENV: str(denylist)})
    assert terms == ["Project-Nightjar"]


def test_cli_exit_codes(tmp_path, capsys):
    clean = tmp_path / "clean.md"
    clean.write_text("Nothing sensitive here.\n", encoding="utf-8")
    dirty = tmp_path / "dirty.env"
    dirty.write_text("TOKEN=" + SYNTHETIC_SECRETS["github-token"] + "\n", encoding="utf-8")

    assert scanner.main(["--root", str(tmp_path), str(clean)]) == 0
    assert scanner.main(["--root", str(tmp_path), str(dirty)]) == 1
    assert "github-token" in capsys.readouterr().out


def test_history_scan_finds_secret_removed_from_working_tree(tmp_path):
    def git(*args):
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.name", "Test")
    git("config", "user.email", "test" + "@example.com")
    leaked = tmp_path / "config.txt"
    leaked.write_text(SYNTHETIC_SECRETS["aws-access-key-id"] + "\n", encoding="utf-8")
    git("add", "config.txt")
    git("commit", "-q", "-m", "add config")
    leaked.write_text("removed\n", encoding="utf-8")
    git("commit", "-q", "-am", "remove secret")

    assert scanner.scan_files([leaked], tmp_path) == []
    history = scanner.scan_history(tmp_path)
    assert "aws-access-key-id" in {f.rule for f in history}
