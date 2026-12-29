"""Regenerate or check ``docs/demo-output.md`` from the real demonstrations.

    python scripts/demo_output.py --check    # exit 1 if the page differs from a fresh run
    python scripts/demo_output.py --write    # rewrite the page from a fresh run

Each demo runs in-process, in its own new temporary work directory, with ``--fixed-clock``. Your
own ``runs/`` history is never read or changed. No network access or API key is needed.

**No normalization is applied.** The fixed clock makes the output deterministic, and neither demo
prints paths, real timestamps or other environment-dependent values. The page is the demo output
exactly as printed, wrapped in Markdown code blocks.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAGE = ROOT / "docs" / "demo-output.md"

DEMOS = (
    ("Guardrail", "guardrail --fixed-clock demo --scripted-reviews --reset",
     "guardrail.cli", ["--fixed-clock", "demo", "--scripted-reviews", "--reset"]),
    ("DeskFlow", "deskflow --fixed-clock demo --reset",
     "deskflow.cli", ["--fixed-clock", "demo", "--reset"]),
)

HEADER = """# Actual demonstration output

This page is the **verbatim output** of the two documented demos, generated from the code in this
repository. It is not an illustration. `tests/docs/test_demo_output.py` re-runs both demos and
fails if this page differs from their output by a single character.

- Mode: **MOCK**. Responses are scripted fixtures; no AI model, network, payment, email or CRM
  system is used. All customers, orders and amounts are synthetic.
- `--fixed-clock` makes the output deterministic. Each demo ran in a fresh, empty work directory.
- No values are normalized or removed.

Regenerate this page with `python scripts/demo_output.py --write`; check it with
`python scripts/demo_output.py --check`.

What to look for is explained in the [walkthrough](walkthrough.md). The output is long by design:
it shows every verdict, review decision and safety check.
"""


def run_demo(module: str, args: list[str], workdir: Path) -> tuple[int, str]:
    """Run one demo's ``main`` in-process with its own work directory; return (exit, output)."""
    cli = __import__(module, fromlist=["main"])
    lines: list[str] = []
    code = cli.main(["--workdir", str(workdir), *args], out=lines.append)
    return code, "\n".join(lines)


def render() -> str:
    parts = [HEADER]
    for title, command, module, args in DEMOS:
        with tempfile.TemporaryDirectory(prefix="demo-output-") as tmp:
            code, output = run_demo(module, args, Path(tmp))
        if code != 0:
            raise RuntimeError(f"{command} exited with status {code}")
        parts.append(f"## {title}\n\n```text\n$ {command}\n{output}\n```\n")
    return "\n".join(parts)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="compare the page with a fresh run")
    mode.add_argument("--write", action="store_true", help="rewrite the page from a fresh run")
    args = parser.parse_args(argv)
    fresh = render()
    if args.write:
        PAGE.write_bytes(fresh.encode("utf-8"))
        print(f"wrote {PAGE.relative_to(ROOT).as_posix()}")
        return 0
    current = PAGE.read_bytes().decode("utf-8") if PAGE.exists() else ""
    if current == fresh:
        print(f"{PAGE.relative_to(ROOT).as_posix()} matches a fresh run")
        return 0
    print(f"{PAGE.relative_to(ROOT).as_posix()} differs from a fresh run; "
          "regenerate it with: python scripts/demo_output.py --write")
    return 1


if __name__ == "__main__":
    sys.exit(main())
