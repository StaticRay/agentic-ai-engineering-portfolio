"""P5-R4 (NF-9): malformed state files fail with a bounded message, never a traceback."""

from __future__ import annotations

import json

import pytest
from deskflow import cli as deskflow_cli
from guardrail import cli as guardrail_cli
from guardrail.escalation import _items_hash
from portfolio_core.audit import main as audit_main
from portfolio_core.audit import verify_log

MARKER = "PRIVATE-MARKER"
AUDIT, QUEUE = "audit.jsonl", "escalations.json"
HUGE, DEEP = "9" * 5000, '{"a":' * 100_000
APPS = {"guardrail": guardrail_cli, "deskflow": deskflow_cli}


def bad_queue(text: str, kind: str) -> str:
    if kind == "huge-integer":
        return text.replace('"format": 4', f'"{MARKER}": {HUGE}, "format": 4')
    if kind == "surrogate":
        return text.replace('"outcome_note": ""', f'"outcome_note": "{MARKER}\\ud800"', 1)
    if kind == "deep":
        return DEEP
    envelope = json.loads(text)  # NaN in a binding, with a correct file checksum
    next(i for i in envelope["items"] if i["binding"])["binding"][MARKER] = float("nan")
    envelope["items_sha256"] = _items_hash(envelope["items"])
    return json.dumps(envelope)


def bad_record(kind: str) -> str:
    value = {"huge-integer": HUGE, "surrogate": '"\\ud800"', "deep": DEEP}[kind]
    zero = "0" * 64
    return (f'{{"seq":0,"ts":"t","event":"e","actor":"a","data":{{"{MARKER}":{value}}},'
            f'"prev_hash":"{zero}","hash":"{zero}"}}\n')


@pytest.fixture(params=sorted(APPS))
def app(request, tmp_path, capsys):
    module = APPS[request.param]

    def run(*argv):
        capsys.readouterr()
        code = module.main(["--workdir", str(tmp_path), *argv])
        out = capsys.readouterr()
        return code, out.out + out.err

    assert run("demo")[0] == 0
    return tmp_path, run


def check(app, name, content, commands):
    workdir, run = app
    (workdir / name).write_text(content, encoding="utf-8", newline="\n")
    before = {p.name: p.read_bytes() for p in workdir.iterdir()}
    for argv in commands:
        code, text = run(*argv)  # an uncaught exception would fail here
        assert code == 1, argv
        assert MARKER not in text and len(text) < 500
    assert {p.name: p.read_bytes() for p in workdir.iterdir()} == before


@pytest.mark.parametrize("kind", ["huge-integer", "surrogate", "deep", "nan-binding"])
def test_malformed_queue(app, kind):
    content = bad_queue((app[0] / QUEUE).read_text(encoding="utf-8"), kind)
    check(app, QUEUE, content, [("review", "list"), ("review", "execute", "ESC-0002"),
                                ("review", "recover", "ESC-0002", "--reviewer", "R")])


@pytest.mark.parametrize("kind", ["huge-integer", "surrogate", "deep"])
def test_malformed_audit_log(app, kind, capsys):
    content = (app[0] / AUDIT).read_text(encoding="utf-8") + bad_record(kind)
    check(app, AUDIT, content, [("review", "list"), ("review", "execute", "ESC-0002"),
                                ("audit", "verify")])
    result = verify_log(app[0] / AUDIT)
    assert not result.ok and "unreadable record" in result.errors[0]
    assert audit_main(["verify", str(app[0] / AUDIT)]) == 1


@pytest.mark.parametrize("name", ["store.json", "operations.json"])
@pytest.mark.parametrize("content", [DEEP, f'{{"format": {HUGE}}}'], ids=["deep", "huge-integer"])
def test_malformed_deskflow_storage(tmp_path, capsys, name, content):
    base = ["--workdir", str(tmp_path)]
    assert deskflow_cli.main([*base, "demo"]) == 0
    (tmp_path / name).write_text(content, encoding="utf-8")
    capsys.readouterr()
    assert deskflow_cli.main([*base, "operations"]) == 1
    assert "unreadable" in capsys.readouterr().err
    assert (tmp_path / name).read_text(encoding="utf-8") == content


def test_programming_errors_are_not_hidden(tmp_path, monkeypatch):
    """Only parsing failures are translated; an unexpected error still surfaces."""
    monkeypatch.setattr(guardrail_cli, "cmd_review", lambda *a: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        guardrail_cli.main(["--workdir", str(tmp_path), "review", "list"])
