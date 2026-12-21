"""vca-report docs: the blocks of README.md and docs/architecture.md that come from code."""

import re
from pathlib import Path

import pytest

from vca.report import build, docs

REPO = Path(__file__).resolve().parents[2]


def test_the_tool_table_has_every_tool_with_its_title_and_four_hints():
    rows = [line for line in docs.tool_table().splitlines() if line.startswith("| fabric") or
            line.startswith("| probe")]  # fmt: skip
    assert len(rows) == 17  # Section 3.12: 9 fabric-ro, 5 fabric-rw, 3 probe
    assert "| fabric-rw | `apply_change` | Apply a change | no | yes | no | no |" in rows
    assert "| fabric-ro | `find_drift` | Find drift from the SoT | yes | no | yes | no |" in rows
    assert "| probe | `continuous_ping` | Start a continuous ping | no | no | no | no |" in rows


def test_the_state_diagram_has_one_arrow_per_move_and_marks_the_final_states():
    text = docs.state_diagram()
    assert text.startswith("```mermaid\nstateDiagram-v2\n") and text.endswith("```")
    moves = re.findall(r"^    ([A-Z_]+) --> ([A-Z_]+)$", text, re.MULTILINE)
    assert len(moves) == 23
    assert ("AWAITING_APPROVAL", "EXPIRED") in moves and (
        "ROLLING_BACK",
        "NEEDS_ATTENTION",
    ) in moves
    assert "    [*] --> RECEIVED" in text
    finals = re.findall(r"^    ([A-Z_]+) --> \[\*\]$", text, re.MULTILINE)
    assert sorted(finals) == ["CONFIRMED", "EXPIRED", "NEEDS_ATTENTION", "REJECTED", "ROLLED_BACK",
                              "ROLLED_BACK_BY_DEVICE"]  # fmt: skip


@pytest.mark.parametrize("path", sorted(str(p) for p in docs.BLOCKS))
def test_the_committed_docs_hold_what_vca_report_docs_writes(path):
    doc = (REPO / path).read_text()
    for name, make in docs.BLOCKS[Path(path)].items():
        start, _ = build.markers(name)
        assert start in doc, f"{path} has no {name} block"
        assert build.splice(doc, name, make()) == doc, f"{path}: run uv run vca-report docs"


def test_docs_rewrites_only_the_blocks(tmp_path):
    (tmp_path / "docs").mkdir()
    start, end = build.markers("tools")
    (tmp_path / "README.md").write_text(f"# Title\n\nBefore.\n\n{start}\nold\n{end}\n\nAfter.\n")
    s_start, s_end = build.markers("states")
    (tmp_path / "docs" / "architecture.md").write_text(
        f"# A\n\n{start}\n{end}\n\n{s_start}\n{s_end}\n"
    )
    written = docs.write(tmp_path)
    assert sorted(p.name for p in written) == ["README.md", "architecture.md"]
    readme = (tmp_path / "README.md").read_text()
    assert readme.startswith("# Title\n\nBefore.\n\n" + start + "\n| Server |")
    assert readme.endswith(end + "\n\nAfter.\n") and "old" not in readme
    assert docs.write(tmp_path) == []  # a second run changes nothing


def test_the_readme_diagrams_are_the_ones_in_architecture_md():
    diagrams = re.findall(r"```mermaid\n.*?```", (REPO / "README.md").read_text(), re.DOTALL)
    architecture = (REPO / "docs" / "architecture.md").read_text()
    assert len(diagrams) == 2  # components and the change lifecycle
    assert all(d in architecture for d in diagrams)
