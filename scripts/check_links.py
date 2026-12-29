"""Check local Markdown links, heading anchors and Mermaid block structure. No network access.

    python scripts/check_links.py            # check every public Markdown file in the repository
    python scripts/check_links.py FILE ...   # check only these files

Exit status 0 means no problems were found, and 1 means at least one was reported. The script
uses only the Python standard library.

What is checked:

* ``[text](target)`` and ``![alt](target)`` links outside code. A relative file or directory
  target must exist inside the repository. ``#anchor`` and ``file.md#anchor`` must match a
  heading in the target file, or an explicit ``<a id="...">``/``<a name="...">``.
* Every ```` ```mermaid ```` block must start with a known diagram type and have balanced
  ``subgraph``/``end`` lines.

Known limitations:

* External ``http(s)`` and ``mailto`` links are listed as skipped, never fetched.
* Heading anchors follow GitHub's slug rules as closely as practical: lower case, punctuation
  removed, spaces become hyphens, repeats get ``-1``, ``-2``. Unusual headings (HTML, emoji)
  may slug differently on GitHub. Line anchors such as ``#L10`` are not checked.
* The Mermaid check is structural only. It does **not** render diagrams, so a diagram that
  passes may still fail to render on GitHub.
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SKIP_DIRS = {".git", ".venv", "venv", "internal", "runs", "build", "dist", "node_modules",
             "__pycache__", ".pytest_cache", ".ruff_cache"}
LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
HTML_ANCHOR = re.compile(r"<a\s+(?:id|name)=\"([^\"]+)\"", re.IGNORECASE)
INLINE_CODE = re.compile(r"`[^`]*`")
MERMAID_TYPES = ("flowchart", "graph", "stateDiagram", "stateDiagram-v2", "sequenceDiagram",
                 "classDiagram", "erDiagram", "journey", "gantt", "pie", "mindmap", "timeline")


@dataclass(frozen=True)
class Problem:
    file: str
    line: int
    message: str

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.message}"


def slug(text: str) -> str:
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_~]", "", text).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def _lines_outside_code(text: str):
    """Yield (line_no, line) for every line that is not inside a fenced code block."""
    fence = None
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if fence is None and stripped.startswith(("```", "~~~")):
            fence = stripped[:3]
            continue
        if fence is not None:
            if stripped.startswith(fence):
                fence = None
            continue
        yield number, line


def anchors(path: Path) -> set[str]:
    text = path.read_text(encoding="utf-8")
    found: set[str] = set()
    counts: dict[str, int] = {}
    for _number, line in _lines_outside_code(text):
        found.update(HTML_ANCHOR.findall(line))
        match = HEADING.match(line)
        if match:
            base = slug(match.group(2))
            n = counts.get(base, 0)
            counts[base] = n + 1
            found.add(base if n == 0 else f"{base}-{n}")
    return found


def mermaid_problems(path: Path, rel: str) -> list[Problem]:
    problems: list[Problem] = []
    block: list[tuple[int, str]] | None = None
    start = 0
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        stripped = line.strip()
        if block is None:
            if stripped == "```mermaid":
                block, start = [], number
            continue
        if stripped.startswith("```"):
            body = [(n, s.strip()) for n, s in block if s.strip()
                    and not s.strip().startswith("%%")]
            if not body or body[0][1].split()[0] not in MERMAID_TYPES:
                problems.append(Problem(rel, start, "mermaid block has no known diagram type"))
            opened = sum(1 for _n, s in body if s.split()[0] == "subgraph")
            closed = sum(1 for _n, s in body if s == "end")
            if opened != closed:
                problems.append(Problem(rel, start, f"mermaid block has {opened} subgraph(s) "
                                                    f"but {closed} end(s)"))
            block = None
            continue
        block.append((number, line))
    if block is not None:
        problems.append(Problem(rel, start, "mermaid block is never closed"))
    return problems


def check_file(path: Path, root: Path = ROOT) -> tuple[list[Problem], int]:
    """Return the problems in one file and the number of external links skipped."""
    rel = path.relative_to(root).as_posix()
    problems = mermaid_problems(path, rel)
    skipped = 0
    cache: dict[Path, set[str]] = {}
    for number, line in _lines_outside_code(path.read_text(encoding="utf-8")):
        for target in LINK.findall(INLINE_CODE.sub("", line)):
            if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.IGNORECASE):
                skipped += 1  # http, https, mailto: not fetched
                continue
            file_part, _, anchor = target.partition("#")
            dest = path if not file_part else (path.parent / file_part).resolve()
            try:
                dest.relative_to(root.resolve())
            except ValueError:
                problems.append(Problem(rel, number, f"link leaves the repository: {target}"))
                continue
            if not dest.exists():
                problems.append(Problem(rel, number, f"missing link target: {target}"))
                continue
            if anchor and dest.is_file() and dest.suffix == ".md":
                known = cache.setdefault(dest, anchors(dest))
                if anchor.lower() not in known:
                    problems.append(Problem(rel, number, f"missing anchor: {target}"))
    return problems, skipped


def markdown_files(root: Path = ROOT) -> list[Path]:
    return sorted(p for p in root.rglob("*.md")
                  if not any(part in SKIP_DIRS or part.endswith(".egg-info")
                             for part in p.relative_to(root).parts))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("files", nargs="*", type=Path)
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    root = args.root.resolve()
    files = [f.resolve() for f in args.files] if args.files else markdown_files(root)
    problems: list[Problem] = []
    skipped = 0
    for path in files:
        found, ext = check_file(path, root)
        problems.extend(found)
        skipped += ext
    for problem in problems:
        print(problem)
    print(f"checked {len(files)} Markdown file(s): {len(problems)} problem(s); "
          f"{skipped} external link(s) skipped (not fetched)")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
