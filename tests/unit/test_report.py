"""vca-report build, from a recorded lab run (tests/fixtures/corpus-run: S03, S12 and metrics.json
of the Phase 10 run that scored 16 of 16, with the backend the runner now records)."""

import json
import re
import shutil
from pathlib import Path

import pytest

from vca.report import build

REPO = Path(__file__).resolve().parents[2]
RECORDED = REPO / "tests" / "fixtures" / "corpus-run"
START, END = build.START, build.END


@pytest.fixture
def root(tmp_path):
    shutil.copytree(REPO / "corpus" / "scenarios", tmp_path / "corpus" / "scenarios")
    (tmp_path / "sot").mkdir()
    shutil.copy(REPO / "sot" / "fabric.yaml", tmp_path / "sot" / "fabric.yaml")
    (tmp_path / "docs").mkdir()
    return tmp_path


def recorded_run(root: Path, name: str, backend: str | None = "lab") -> Path:
    run = root / "run" / "corpus" / name
    shutil.copytree(RECORDED, run)
    metrics = json.loads((run / "metrics.json").read_text())
    if backend is None:
        del metrics["backend"]
    else:
        metrics["backend"] = backend
    (run / "metrics.json").write_text(json.dumps(metrics))
    return run


def section(root: Path) -> str:
    text = (root / "docs" / "results.md").read_text()
    return text[text.index(START) : text.index(END)]


def test_the_matrix_timings_and_drain_come_from_the_recorded_run(root):
    build.build(root, [recorded_run(root, "20261220T210755Z")])
    text = section(root)
    assert "| S03 | Create web | CONFIRMED | PASS |" in text
    assert "| S12 | Renderer touches the underlay | REJECTED | PASS |" in text
    assert "| S04 | Create app | CONFIRMED | not run |" in text
    assert "| S03 | 1.537 | 6.532 | 16.569 | 0.263 |" in text
    assert "| lab 20261220T210755Z | 1239 | 1239 | 0 | 0.00 % |" in text


def test_a_result_that_does_not_match_shows_why(root):
    run = recorded_run(root, "20261220T210755Z")
    result = json.loads((run / "S03.json").read_text())
    (run / "S03.json").write_text(json.dumps(result | {"final_state": "ROLLED_BACK"}))
    build.build(root, [run])
    assert "| S03 | Create web | CONFIRMED | FAIL: final state ROLLED_BACK, expected CONFIRMED" in (
        section(root)
    )


def test_text_from_a_result_cannot_break_the_markdown_table_or_add_html(root):
    run = recorded_run(root, "20261220T210755Z")
    result = json.loads((run / "S03.json").read_text())
    (run / "S03.json").write_text(json.dumps(result | {"error": "a | b\n<img>"}))
    build.build(root, [run])
    assert "| FAIL: runner: a \\| b &lt;img&gt; |" in section(root)


def test_by_default_the_newest_run_of_each_backend_side_by_side(root):
    recorded_run(root, "20261219T100000Z")  # an older lab run
    recorded_run(root, "20261220T100000Z")
    recorded_run(root, "20261220T120000Z", backend="sim")
    recorded_run(root, "20261220T130000Z", backend=None)  # from before runs named their backend
    build.build(root)
    text = section(root)
    assert "| Scenario | Title | Expected | lab 20261220T100000Z | sim 20261220T120000Z |" in text
    assert "20261219T100000Z" not in text and "20261220T130000Z" not in text


def test_with_no_run_it_says_how_to_make_one(root):
    with pytest.raises(build.ReportError, match="vca-corpus run"):
        build.build(root)


def test_the_generated_section_is_replaced_and_the_rest_of_results_md_is_kept(root):
    page = root / "docs" / "results.md"
    page.write_text(f"# Results\n\nWritten by hand.\n\n{START}\nold numbers\n{END}\n\nAfter.\n")
    run = recorded_run(root, "20261220T210755Z")
    build.build(root, [run])
    once = page.read_text()
    assert once.startswith("# Results\n\nWritten by hand.\n\n" + START)
    assert once.endswith(END + "\n\nAfter.\n") and "old numbers" not in once
    build.build(root, [run])
    assert page.read_text() == once


def test_a_results_md_without_the_markers_gets_the_section_at_the_end(root):
    page = root / "docs" / "results.md"
    page.write_text("# Results\n")
    build.build(root, [recorded_run(root, "20261220T210755Z")])
    assert page.read_text().startswith("# Results\n\n" + START)


def test_claude_usage_is_summed_per_model_and_purpose(root):
    usage = [
        {
            "model": "claude-haiku-5-5",
            "purpose": "intent",
            "input_tokens": 4709,
            "output_tokens": 40,
        },
        {
            "model": "claude-haiku-5-5",
            "purpose": "intent",
            "input_tokens": 5287,
            "output_tokens": 41,
        },
    ]
    (root / "run").mkdir()
    (root / "run" / "usage.jsonl").write_text("".join(json.dumps(u) + "\n" for u in usage))
    build.build(root, [recorded_run(root, "20261220T210755Z")])
    assert "| claude-haiku-5-5 | intent | 2 | 9996 | 81 |" in section(root)


def test_without_claude_runs_the_report_says_so(root):
    build.build(root, [recorded_run(root, "20261220T210755Z")])
    assert "No Claude runs recorded." in section(root)


def test_versions_name_the_images_and_the_pinned_packages(root):
    build.build(root, [recorded_run(root, "20261220T210755Z")])
    text = section(root)
    assert "| nokia_srlinux | ghcr.io/nokia/srlinux:26.7.2 |" in text
    assert "| a2a-sdk | 1.4.1 |" in text and "| mcp | 2.3.0 |" in text


def test_index_html_is_one_file_with_no_external_reference_and_escapes_what_it_shows(root):
    run = recorded_run(root, "<b>run")
    result = json.loads((run / "S03.json").read_text())
    (run / "S03.json").write_text(json.dumps(result | {"error": "<script>alert(1)</script>"}))
    _, page = build.build(root, [run])
    html = page.read_text()
    assert page == root / "run" / "report" / "index.html"
    assert "<table>" in html and "Create web" in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html and "<script>" not in html
    assert "<th>lab &lt;b&gt;run</th>" in html and "<b>" not in html
    assert not re.search(r"\b(src|href)\s*=|url\(|@import|<link", html, re.IGNORECASE)


def test_changes_the_claude_brain_planned_are_counted_by_final_state(root):
    from vca.agents.change import records

    for brain, change_id in (("claude", "01a2956c-0000-7000-8000-000000000001"),
                             ("scripted", "01a2956c-0000-7000-8000-000000000002")):  # fmt: skip
        records.new(root, change_id=change_id, task_id="t", context_id="c", requester="r",
                    request="create segment web", brain=brain)  # fmt: skip
    (root / "run" / "usage.jsonl").write_text(
        json.dumps(
            {
                "model": "claude-haiku-5-5",
                "purpose": "intent",
                "input_tokens": 1,
                "output_tokens": 1,
            }
        )
        + "\n"  # fmt: skip
    )
    build.build(root, [recorded_run(root, "20261220T210755Z")])
    assert "| RECEIVED | 1 |" in section(root)
