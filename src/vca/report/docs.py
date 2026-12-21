"""vca-report docs: the blocks of README.md and docs/architecture.md that come from the code, so the
docs cannot drift from it. tests/unit/test_report_docs.py fails when a committed file differs."""

from collections.abc import Callable
from pathlib import Path

from vca.agents.change.statemachine import FINAL, TRANSITIONS, State
from vca.mcp_servers.catalog import CATALOG
from vca.report.build import splice


def _yes(value: bool) -> str:
    return "yes" if value else "no"


def tool_table() -> str:
    """Section 3.12 as the code has it: every MCP tool with its title and all four hints."""
    lines = ["| Server | Tool | Title | Read-only | Destructive | Idempotent | Open world |",
             "|---|---|---|---|---|---|---|"]  # fmt: skip
    for t in CATALOG:
        hints = (t.read_only, t.destructive, t.idempotent, t.open_world)
        lines.append(f"| {t.server} | `{t.name}` | {t.title} | {' | '.join(map(_yes, hints))} |")
    return "\n".join(lines)


def state_diagram() -> str:
    """Every move statemachine.py allows, as a mermaid state diagram."""
    order = list(State)
    lines = ["```mermaid", "stateDiagram-v2", f"    [*] --> {State.RECEIVED}"]
    for state in order:
        lines += [f"    {state} --> {to}" for to in sorted(TRANSITIONS[state], key=order.index)]
    lines += [f"    {state} --> [*]" for state in order if state in FINAL]
    return "\n".join([*lines, "```"])


BLOCKS: dict[Path, dict[str, Callable[[], str]]] = {
    Path("README.md"): {"tools": tool_table},
    Path("docs/architecture.md"): {"tools": tool_table, "states": state_diagram},
}


def write(root: Path) -> list[Path]:
    """Rewrite every block; return the files that changed."""
    changed = []
    for path, blocks in BLOCKS.items():
        target = Path(root) / path
        doc = target.read_text()
        new = doc
        for name, make in blocks.items():
            new = splice(new, name, make())
        if new != doc:
            target.write_text(new)
            changed.append(target)
    return changed
