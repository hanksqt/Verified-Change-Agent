"""What `tools/list` puts on the wire matches the Section 3.12 catalog; the surface is static."""

import ast
import asyncio
import importlib
from pathlib import Path

import pytest

from vca.mcp_servers import catalog

MODULES = {
    "fabric-ro": "vca.mcp_servers.fabric_ro",
    "fabric-rw": "vca.mcp_servers.fabric_rw",
    "probe": "vca.mcp_servers.probe",
}
SOURCE = Path(__file__).resolve().parents[2] / "src" / "vca" / "mcp_servers"


def wire(server):
    module = importlib.import_module(MODULES[server])
    tools = asyncio.run(module.server.list_tools())
    return [t.model_dump(by_alias=True, exclude_none=True) for t in tools]


def test_the_catalog_is_the_section_3_12_table():
    assert {s: [t.name for t in catalog.tools_of(s)] for s in MODULES} == {
        "fabric-ro": ["list_devices", "list_services", "get_state", "bgp_summary",
                      "evpn_service_status", "snapshot", "diff_changeset", "pending_commits",
                      "find_drift"],
        "fabric-rw": ["plan_change", "apply_change", "confirm_change", "cancel_change",
                      "extend_change"],
        "probe": ["ping", "continuous_ping", "ping_result"],
    }  # fmt: skip
    hints = {
        t.name: (t.read_only, t.destructive, t.idempotent, t.open_world) for t in catalog.CATALOG
    }
    assert hints["snapshot"] == (False, False, False, False)
    assert hints["apply_change"] == (False, True, False, False)
    assert hints["confirm_change"] == hints["cancel_change"] == (False, True, True, False)
    assert hints["continuous_ping"] == hints["extend_change"] == (False, False, False, False)


@pytest.mark.parametrize("server", sorted(MODULES))
def test_tools_list_carries_the_catalog_exactly(server):
    tools = wire(server)
    assert sorted(t["name"] for t in tools) == sorted(t.name for t in catalog.tools_of(server))
    for t in tools:
        want = catalog.spec(t["name"])
        assert t["title"] == want.title
        assert t["description"] and "\n" not in t["description"] and len(t["description"]) <= 160
        assert t["outputSchema"]["type"] == "object"
        assert t["annotations"] == {
            "title": want.title,
            "readOnlyHint": want.read_only,
            "destructiveHint": want.destructive,
            "idempotentHint": want.idempotent,
            "openWorldHint": False,
        }
        assert all(type(v) is bool for k, v in t["annotations"].items() if k.endswith("Hint"))
        for name, prop in t["inputSchema"].get("properties", {}).items():
            assert prop.get("description"), f"{t['name']}.{name} has no description"


@pytest.mark.parametrize("server", sorted(MODULES))
def test_no_tool_is_both_read_only_and_destructive(server):
    for t in wire(server):
        assert not (t["annotations"]["readOnlyHint"] and t["annotations"]["destructiveHint"])


@pytest.mark.parametrize("server", ["fabric-ro", "probe"])
def test_the_read_servers_have_no_destructive_tool(server):
    assert not any(t["annotations"]["destructiveHint"] for t in wire(server))


def _nested_tool_calls(tree: ast.AST) -> list[int]:
    """Lines of `.tool(` calls inside an if, a loop, a try or a function body."""
    found = []

    def visit(node, nested):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr == "tool" and nested:
                found.append(node.lineno)
        blocks = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.Try, ast.With, ast.AsyncWith,
                  ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)  # fmt: skip
        for child in ast.iter_child_nodes(node):
            # A decorator belongs to the function's own level, not to its body.
            inner = nested or (
                isinstance(node, blocks) and child not in getattr(node, "decorator_list", [])
            )
            visit(child, inner)

    visit(tree, False)
    return found


def test_every_tool_is_registered_at_module_top_level():
    for path in sorted(SOURCE.glob("*.py")):
        lines = _nested_tool_calls(ast.parse(path.read_text()))
        assert not lines, f"{path.name}: .tool( inside a block at line {lines}"


def test_the_scanner_catches_a_tool_inside_an_if_or_a_function():
    assert _nested_tool_calls(ast.parse("if x:\n    s.tool()(f)\n")) == [2]
    assert _nested_tool_calls(ast.parse("def f():\n    s.tool()(g)\n")) == [2]
    assert _nested_tool_calls(ast.parse("@s.tool(title='t')\ndef f():\n    pass\n")) == []
