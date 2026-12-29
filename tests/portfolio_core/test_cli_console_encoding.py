"""P5-R2 (FR-02): a valid Unicode reviewer name never crashes either CLI because of the console
encoding. Output is redirected to pipes with a legacy code page forced, the case that failed
before. The stored value stays exact; only the console presentation is escaped.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import guardrail
import pytest

PROJECTS = Path(guardrail.__file__).resolve().parents[1]
REVIEWER = "山田"  # outside the cp1252 code page
ESCAPED = "\\u5c71\\u7530"


def cli(module, workdir, *args):
    env = {**os.environ, "PYTHONIOENCODING": "cp1252",
           "PYTHONPATH": os.pathsep.join([str(PROJECTS), os.environ.get("PYTHONPATH", "")])}
    return subprocess.run(
        [sys.executable, "-m", module, "--workdir", str(workdir), "--fixed-clock", *args],
        capture_output=True, env=env, timeout=120, check=False)


def first_pending(workdir):
    data = json.loads((workdir / "escalations.json").read_text(encoding="utf-8"))
    return next(i["id"] for i in data["items"]
                if i["kind"] == "review_decision" and i["state"] == "PENDING")


def stored_reviewer(workdir, item_id):
    data = json.loads((workdir / "escalations.json").read_text(encoding="utf-8"))
    item = next(i for i in data["items"] if i["id"] == item_id)
    return item["decision"]["reviewer"]


@pytest.mark.parametrize("module", ["guardrail.cli", "deskflow.cli"])
def test_unicode_reviewer_on_a_legacy_redirected_console(tmp_path, module):
    assert cli(module, tmp_path, "demo").returncode == 0
    item_id = first_pending(tmp_path)

    decided = cli(module, tmp_path, "review", "decide", item_id, "--decision", "reject",
                  "--reviewer", REVIEWER, "--note", "reviewed")
    assert decided.returncode == 0, decided.stderr.decode("cp1252", "replace")
    assert b"Traceback" not in decided.stderr and b"UnicodeEncodeError" not in decided.stderr
    assert ESCAPED in decided.stdout.decode("cp1252")
    assert stored_reviewer(tmp_path, item_id) == REVIEWER  # stored exactly, not escaped

    shown = cli(module, tmp_path, "review", "show", item_id)
    assert shown.returncode == 0 and ESCAPED in shown.stdout.decode("cp1252")

    recovered = cli(module, tmp_path, "review", "recover", item_id, "--reviewer", REVIEWER)
    assert recovered.returncode == 0 and b"nothing to recover" in recovered.stdout

    refused = cli(module, tmp_path, "review", "decide", item_id, "--decision", "approve",
                  "--reviewer", REVIEWER)  # already decided: a refusal, with its own status
    assert refused.returncode == 1 and b"Traceback" not in refused.stderr
    assert stored_reviewer(tmp_path, item_id) == REVIEWER
