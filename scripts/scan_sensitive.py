"""Deterministic scanner for secrets and private information.

Usage:
    python scripts/scan_sensitive.py                 # scan files git would publish
    python scripts/scan_sensitive.py --history       # also scan every commit's diff
    python scripts/scan_sensitive.py PATH [PATH...]  # scan specific files or directories

Exit codes: 0 means nothing was found, 1 means findings, 2 means a usage or IO error.

What it looks for:
  * provider-style credentials (Anthropic, OpenAI, GitHub, AWS, Slack, Telegram bot tokens)
  * private-key blocks and generic ``secret = "..."`` assignments
  * home-directory paths (``C:\\Users\\<name>``, ``/home/<name>``, ``/Users/<name>``)
  * email addresses other than placeholder or no-reply domains
  * Ethereum-style wallet addresses
  * the local OS account name (skipped when ``CI`` is set)
  * terms from a private denylist file named by ``PORTFOLIO_SCAN_DENYLIST``
    (one term per line). Keep that file OUTSIDE the repository.

Limitations: this is pattern matching, not a guarantee. It can miss secrets in
unusual formats and does not decode base64 or binary files. Run a dedicated
tool such as gitleaks as well before publishing.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path

RULES: dict[str, re.Pattern[str]] = {
    "anthropic-api-key": re.compile(r"sk-ant-[A-Za-z0-9_\-]{20,}"),
    "openai-api-key": re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_\-]{32,}"),
    "github-token": re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
    "aws-access-key-id": re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    "slack-token": re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}"),
    "telegram-bot-token": re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
    "private-key-block": re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----"),
    "secret-assignment": re.compile(
        r"""(?i)\b[\w-]*(?:api[_-]?key|secret|token|passw(?:or)?d)[\w-]*\s*[:=]\s*["'][^"'\s]{12,}["']"""
    ),
    "windows-home-path": re.compile(r"(?i)\b[A-Z]:[\\/]+Users[\\/]+[^\\/\s\"'<>]+"),
    "posix-home-path": re.compile(r"(?:/home/|/Users/|/c/Users/)[A-Za-z0-9._-]+"),
    "email-address": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "ethereum-address": re.compile(r"\b0x[a-fA-F0-9]{40}\b"),
}

ALLOWED_EMAIL_DOMAINS = ("example.com", "example.org", "example.net", "users.noreply.github.com")
ALLOWED_EMAILS = ("noreply@anthropic.com",)
# Placeholders used in documentation. Real home directories never use these names.
ALLOWED_HOME_NAMES = ("<name>", "name", "user", "username", "example", "runner")
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules"}
DENYLIST_ENV = "PORTFOLIO_SCAN_DENYLIST"
MIN_TERM_LENGTH = 4


@dataclass(frozen=True)
class Finding:
    location: str
    line: int
    rule: str
    excerpt: str

    def render(self) -> str:
        return f"{self.location}:{self.line}: [{self.rule}] {self.excerpt}"


def redact(value: str) -> str:
    """Show enough to locate a match without reprinting the secret."""
    if len(value) <= 8:
        return value[:2] + "***"
    return value[:6] + "***" + value[-2:]


def _allowed(rule: str, value: str) -> bool:
    if rule == "email-address":
        lower = value.lower()
        suffixes = tuple(sep + d for d in ALLOWED_EMAIL_DOMAINS for sep in ("@", "."))
        return lower in ALLOWED_EMAILS or lower.endswith(suffixes)
    if rule in ("windows-home-path", "posix-home-path"):
        name = re.split(r"[\\/]+", value.rstrip("\\/"))[-1]
        return name.lower() in ALLOWED_HOME_NAMES
    return False


def build_term_rules(terms: Iterable[str]) -> dict[str, re.Pattern[str]]:
    """Case-insensitive literal rules for private terms (rule names do not reveal the term)."""
    rules: dict[str, re.Pattern[str]] = {}
    for index, term in enumerate(sorted({t.strip() for t in terms if t.strip()}), start=1):
        if len(term) < MIN_TERM_LENGTH:
            raise ValueError(f"denylist term #{index} is shorter than {MIN_TERM_LENGTH} characters")
        rules[f"private-term-{index}"] = re.compile(re.escape(term), re.IGNORECASE)
    return rules


def load_private_terms(env: dict[str, str] | None = None) -> list[str]:
    env = dict(os.environ) if env is None else env
    terms: list[str] = []
    if not env.get("CI"):
        account = Path.home().name
        if len(account) >= MIN_TERM_LENGTH:
            terms.append(account)
    denylist = env.get(DENYLIST_ENV)
    if denylist:
        lines = Path(denylist).read_text(encoding="utf-8").splitlines()
        terms.extend(line for line in lines if line.strip() and not line.lstrip().startswith("#"))
    return terms


def scan_text(
    text: str, location: str, extra_rules: dict[str, re.Pattern[str]] | None = None
) -> list[Finding]:
    rules = {**RULES, **(extra_rules or {})}
    findings: list[Finding] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for rule, pattern in rules.items():
            for match in pattern.finditer(line):
                value = match.group(0)
                if not _allowed(rule, value):
                    findings.append(Finding(location, line_no, rule, redact(value)))
    return findings


def _git_files(root: Path) -> list[Path] | None:
    try:
        out = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return [root / p for p in out.decode("utf-8").split("\0") if p]


def iter_files(paths: Iterable[Path]) -> Iterator[Path]:
    for path in paths:
        if path.is_dir():
            for child in sorted(path.rglob("*")):
                if child.is_file() and not SKIP_DIRS.intersection(child.parts):
                    yield child
        elif path.is_file():
            yield path


def scan_files(files: Iterable[Path], root: Path, extra_rules=None) -> list[Finding]:
    findings: list[Finding] = []
    for file in files:
        try:
            text = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue  # binary file; see limitations
        try:
            location = file.relative_to(root).as_posix()
        except ValueError:
            location = file.name
        findings.extend(scan_text(text, location, extra_rules))
    return findings


def scan_history(root: Path, extra_rules=None) -> list[Finding]:
    """Scan the full patch text and metadata of every commit on every ref."""
    proc = subprocess.run(
        ["git", "log", "--all", "-p", "--format=commit %H%nAuthor: %an <%ae>%n%n%B"],
        cwd=root,
        capture_output=True,
    )
    if proc.returncode != 0:
        # An empty repository has no history to scan.
        return []
    text = proc.stdout.decode("utf-8", errors="replace")
    return scan_text(text, "git-history", extra_rules)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Scan for secrets and private information.")
    parser.add_argument("paths", nargs="*", type=Path)
    parser.add_argument("--history", action="store_true", help="also scan all git history")
    parser.add_argument("--root", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)

    root = args.root.resolve()
    try:
        extra = build_term_rules(load_private_terms())
    except (OSError, ValueError) as exc:
        print(f"error: cannot load private denylist: {exc}", file=sys.stderr)
        return 2

    if args.paths:
        files = list(iter_files(p.resolve() for p in args.paths))
    else:
        files = _git_files(root)
        if files is None:
            files = list(iter_files([root]))
    findings = scan_files(files, root, extra)
    if args.history:
        findings.extend(scan_history(root, extra))

    for finding in findings:
        print(finding.render())
    print(f"scanned {len(files)} file(s){' + history' if args.history else ''}: "
          f"{len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
