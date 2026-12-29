"""The dependency-free documentation link checker (P4, D6), and the repository's own docs."""

from __future__ import annotations

from check_links import ROOT, check_file, main, markdown_files, slug


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_every_public_markdown_file_has_valid_local_links_and_anchors(capsys):
    assert main([]) == 0, capsys.readouterr().out
    names = {p.relative_to(ROOT).as_posix() for p in markdown_files()}
    assert "README.md" in names and not any(n.startswith("internal/") for n in names)


def test_broken_file_link_and_broken_anchors_are_reported(tmp_path):
    _write(tmp_path / "b.md", "# Real heading\n\n## Repeated\n\n## Repeated\n")
    a = _write(tmp_path / "a.md", "\n".join([
        "# Top",
        "[ok](b.md) [ok](b.md#real-heading) [ok](b.md#repeated-1) [ok](#top)",
        "[bad file](missing.md)",
        "[bad anchor](b.md#nope)",
        "[bad local](#absent)",
        "[outside](../elsewhere.md)",
        "[web](https://example.com) `[code](missing-in-code.md)`",
        "```",
        "[fenced](missing-in-fence.md)",
        "```",
    ]))
    problems, skipped = check_file(a, tmp_path)
    messages = sorted(p.message for p in problems)
    assert messages == ["link leaves the repository: ../elsewhere.md",
                        "missing anchor: #absent", "missing anchor: b.md#nope",
                        "missing link target: missing.md"]
    assert skipped == 1


def test_github_style_slugs():
    assert slug("P3 closure: the `reconcile` fix") == "p3-closure-the-reconcile-fix"
    assert slug("Case A — Guardrail closure defects") == "case-a--guardrail-closure-defects"
    assert slug("What this is **not**") == "what-this-is-not"


def test_mermaid_blocks_are_checked_structurally(tmp_path):
    good = _write(tmp_path / "good.md", "```mermaid\nflowchart LR\n  subgraph s\n  A --> B\n"
                                        "  end\n```\n")
    bad = _write(tmp_path / "bad.md", "```mermaid\nnot-a-diagram\n```\n\n```mermaid\n"
                                      "flowchart LR\n  subgraph s\n  A --> B\n```\n")
    assert check_file(good, tmp_path)[0] == []
    messages = [p.message for p in check_file(bad, tmp_path)[0]]
    assert messages == ["mermaid block has no known diagram type",
                        "mermaid block has 1 subgraph(s) but 0 end(s)"]


def test_reports_problems_with_a_nonzero_exit(tmp_path, capsys):
    _write(tmp_path / "x.md", "[bad](nowhere.md)\n")
    assert main(["--root", str(tmp_path)]) == 1
    assert "x.md:1: missing link target: nowhere.md" in capsys.readouterr().out
