"""Every MCP tool's title and hints, the Section 3.12 table as data. Hints are never written inline.

openWorld is false for every tool: each touches only the lab devices and hosts in the SoT.
"""

from dataclasses import dataclass

from mcp.types import ToolAnnotations


@dataclass(frozen=True)
class ToolSpec:
    server: str
    name: str
    title: str
    read_only: bool
    destructive: bool
    idempotent: bool
    open_world: bool = False


CATALOG = (
    ToolSpec("fabric-ro", "list_devices", "List fabric devices", True, False, True),
    ToolSpec("fabric-ro", "list_services", "List services", True, False, True),
    ToolSpec("fabric-ro", "get_state", "Read device state", True, False, True),
    ToolSpec("fabric-ro", "bgp_summary", "BGP summary", True, False, True),
    ToolSpec("fabric-ro", "evpn_service_status", "EVPN service status", True, False, True),
    ToolSpec("fabric-ro", "snapshot", "Take a fabric snapshot", False, False, False),
    ToolSpec("fabric-ro", "diff_changeset", "Diff a plan against running", True, False, True),
    ToolSpec("fabric-ro", "pending_commits", "Show pending commits", True, False, True),
    ToolSpec("fabric-ro", "find_drift", "Find drift from the SoT", True, False, True),
    ToolSpec("fabric-rw", "plan_change", "Plan a change", False, False, False),
    ToolSpec("fabric-rw", "apply_change", "Apply a change", False, True, False),
    ToolSpec("fabric-rw", "confirm_change", "Confirm a change", False, True, True),
    ToolSpec("fabric-rw", "cancel_change", "Cancel a change", False, True, True),
    ToolSpec("fabric-rw", "extend_change", "Extend the rollback window", False, False, False),
    ToolSpec("probe", "ping", "Ping between lab hosts", True, False, True),
    ToolSpec("probe", "continuous_ping", "Start a continuous ping", False, False, False),
    ToolSpec("probe", "ping_result", "Read a continuous ping", True, False, True),
)

_BY_NAME = {t.name: t for t in CATALOG}


def spec(name: str) -> ToolSpec:
    return _BY_NAME[name]


def tools_of(server: str) -> list[ToolSpec]:
    return [t for t in CATALOG if t.server == server]


def annotations(name: str) -> ToolAnnotations:
    """All four hints as explicit booleans, plus the title for clients that read only this."""
    t = spec(name)
    return ToolAnnotations(
        title=t.title,
        read_only_hint=t.read_only,
        destructive_hint=t.destructive,
        idempotent_hint=t.idempotent,
        open_world_hint=t.open_world,
    )
