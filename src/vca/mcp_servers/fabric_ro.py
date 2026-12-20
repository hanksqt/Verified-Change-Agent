"""fabric-ro (127.0.0.1:8202, scope fabric:read): reads the fabric as the device user vca-ro.

Every tool is registered here at module top level, with its title and hints from the catalog.
"""

from typing import Annotated, Any, Literal

from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from vca import sot
from vca.checks import drift, health
from vca.checks import snapshot as snapshots
from vca.checks.core import GnmiReader
from vca.checks.postcheck import op_differences
from vca.device.values import entries
from vca.intent import mac_vrf
from vca.mcp_servers import catalog, fabric_common
from vca.mcp_servers.fabric_common import device_errors, root

server, verifier = fabric_common.make_server(
    "fabric-ro",
    "Fabric (read-only)",
    "Reads the lab fabric as vca-ro: devices, services, BGP, EVPN, plan diffs and pending commits. "
    "It cannot write; changes go through fabric-rw and need an approval token.",
)

Device = Annotated[str, Field(description="A switch of the fabric, for example leaf1.")]
PREFIXES = {"mac-": "l2_segment", "ipvrf-": "l3_tenant"}


def _reader() -> GnmiReader:
    return fabric_common.reader("vca-ro")


def _tool(name: str) -> dict:
    return {
        "name": name,
        "title": catalog.spec(name).title,
        "annotations": catalog.annotations(name),
    }


class DeviceInfo(BaseModel):
    name: str
    kind: str
    role: str
    loopback: str | None


class Devices(BaseModel):
    devices: list[DeviceInfo]


@server.tool(**_tool("list_devices"))
def list_devices() -> Devices:
    """Every device in the source of truth, with its kind, role and loopback."""
    fabric = sot.load(root()).fabric
    roles = sot.switch_roles(fabric)
    return Devices(
        devices=[
            DeviceInfo(name=name, kind=d["kind"], loopback=d.get("loopback"),
                       role=roles.get(name, "host" if d["kind"] == "linux" else d["kind"]))
            for name, d in sorted(fabric["devices"].items())
        ]
    )  # fmt: skip


class ServiceInfo(BaseModel):
    name: str
    type: str
    in_sot: bool
    leaves: list[str]


class Services(BaseModel):
    services: list[ServiceInfo]


@server.tool(**_tool("list_services"))
def list_services() -> Services:
    """Services in the source of truth and the leaves that hold each one."""
    current = sot.load(root())
    reader = _reader()
    found: dict[tuple[str, str], set[str]] = {}
    for name, svc in current.services.items():
        found[(name, svc.type)] = set()
    for leaf, role in sot.switch_roles(current.fabric).items():
        if role != "leaf":
            continue
        with device_errors(f"read {leaf}"):
            instances = [e.keys["name"] for e in reader.read(leaf, "ni_config")]
        for instance in instances:
            for prefix, kind in PREFIXES.items():
                if instance.startswith(prefix):
                    found.setdefault((instance.removeprefix(prefix), kind), set()).add(leaf)
    return Services(
        services=[
            ServiceInfo(name=n, type=t, in_sot=n in current.services, leaves=sorted(leaves))
            for (n, t), leaves in sorted(found.items())
        ]
    )


class StateEntry(BaseModel):
    keys: dict[str, str]
    value: Any


class State(BaseModel):
    device: str
    pattern: str
    entries: list[StateEntry]


@server.tool(**_tool("get_state"))
def get_state(
    device: Device,
    path: Annotated[str, Field(description="A path name or pattern from src/vca/paths.py.")],
) -> State:
    """gNMI Get of one allow-listed path pattern on one switch."""
    role = fabric_common.switch(root(), device)
    spec = fabric_common.pattern(path)
    if role not in spec.roles:
        raise ToolError(f"{spec.name} is not read on a {role}")
    with device_errors(f"read {device}"):
        found = _reader().read(device, spec.name)
    return State(
        device=device,
        pattern=spec.pattern,
        entries=[StateEntry(keys=e.keys, value=e.value) for e in found],
    )


class Session(BaseModel):
    peer: str
    state: str | None
    peer_group: str | None
    last_established: str | None


class Bgp(BaseModel):
    device: str
    sessions: list[Session]


@server.tool(**_tool("bgp_summary"))
def bgp_summary(device: Device) -> Bgp:
    """The BGP session table of one switch."""
    fabric_common.switch(root(), device)
    with device_errors(f"read {device}"):
        found = _reader().read(device, "bgp_neighbors")
    return Bgp(
        device=device,
        sessions=[
            Session(peer=e.keys["peer-address"], state=e.value.get("session-state"),
                    peer_group=e.value.get("peer-group"),
                    last_established=e.value.get("last-established"))
            for e in found
        ],
    )  # fmt: skip


class LeafEvpn(BaseModel):
    leaf: str
    imet: int
    want_imet: int
    evpn_macs: int


class EvpnStatus(BaseModel):
    service: str
    vni: int
    leaves: list[LeafEvpn]
    problems: list[str]


@server.tool(**_tool("evpn_service_status"))
def evpn_service_status(
    service: Annotated[str, Field(description="A segment name from the source of truth.")],
) -> EvpnStatus:
    """IMET destinations and EVPN-learnt MACs of one segment on each leaf holding it."""
    current = sot.load(root())
    seg = current.services.get(service)
    if seg is None or seg.type != "l2_segment":
        raise ToolError(f"no segment named {service[:40]} in the SoT")
    leaves = health.hosting(current, seg)
    reader = _reader()
    with device_errors(f"read {service}"):
        problems, counts = health.imet_problems(reader, seg.name, seg.vni, leaves)
        macs = {
            leaf: sum(
                e.keys["name"] == mac_vrf(seg.name) and e.value.get("type") == "evpn"
                for e in reader.read(leaf, "mac_table")
            )
            for leaf in leaves
        }
    return EvpnStatus(
        service=seg.name,
        vni=seg.vni,
        leaves=[LeafEvpn(leaf=leaf, imet=counts[leaf], want_imet=len(leaves) - 1,
                         evpn_macs=macs[leaf]) for leaf in leaves],
        problems=problems,
    )  # fmt: skip


class SnapshotRef(BaseModel):
    id: str
    path: str
    devices: list[str]


@server.tool(**_tool("snapshot"))
def snapshot(
    profile: Annotated[str, Field(description="The Containerlab profile that is up.")] = "full",
) -> SnapshotRef:
    """Read every switch of the profile and store a snapshot under run/snapshots/."""
    current = sot.load(root())
    profiles = current.fabric["profiles"]
    if profile not in profiles:
        raise ToolError(f"no profile named {profile[:40]}")
    nodes = list(sot.switch_roles(current.fabric, profiles[profile]))
    with device_errors("snapshot"):
        taken = snapshots.with_sot(snapshots.take(_reader(), current.fabric, nodes), current)
        path = snapshots.save(taken, root() / "run")
    return SnapshotRef(id=taken["id"], path=str(path), devices=nodes)


class Diff(BaseModel):
    change_id: str
    differences: list[str]
    in_sync: bool


@server.tool(**_tool("diff_changeset"))
def diff_changeset(
    change_id: Annotated[str, Field(description="The change id plan_change returned.")],
) -> Diff:
    """Each op of a stored plan that the running config does not reflect yet."""
    plan = fabric_common.load_plan(root(), change_id)
    with device_errors("diff"):
        found = op_differences(plan.changeset(), _reader())
    return Diff(change_id=change_id, differences=found, in_sync=not found)


class Commit(BaseModel):
    id: int
    status: str | None
    persist_id: str | None
    username: str | None
    started: str | None


class Pending(BaseModel):
    device: str
    pending: list[Commit]


@server.tool(**_tool("pending_commits"))
def pending_commits(device: Device) -> Pending:
    """Commits on one switch that are neither complete nor failed, such as unconfirmed ones."""
    fabric_common.switch(root(), device)
    with device_errors(f"read {device}"):
        found = _reader().read(device, "commits")
    return Pending(
        device=device,
        pending=[
            Commit(id=int(e.keys["id"]), status=e.value.get("status"),
                   persist_id=e.value.get("persist-id"), username=e.value.get("username"),
                   started=e.value.get("started"))
            for e in found
            if e.value.get("status") not in ("complete", "failed")
        ],
    )  # fmt: skip


class DriftFinding(BaseModel):
    device: str
    path: str
    change: Literal["added", "removed", "changed"]
    expected: Any = None
    running: Any = None


class Drift(BaseModel):
    devices: list[str]
    findings: list[DriftFinding]
    in_sync: bool


@server.tool(**_tool("find_drift"))
def find_drift(
    profile: Annotated[str, Field(description="The Containerlab profile that is up.")] = "full",
) -> Drift:
    """Config on each switch that the source of truth does not explain: added, changed, missing."""
    current = sot.load(root())
    profiles = current.fabric["profiles"]
    if profile not in profiles:
        raise ToolError(f"no profile named {profile[:40]}")
    nodes = list(sot.switch_roles(current.fabric, profiles[profile]))
    reader, found = _reader(), []
    for node in nodes:
        with device_errors(f"read {node}"):
            names = reader.config(node, [drift.NI_TYPES])
            instances = [e.keys["name"] for e in entries(names[drift.NI_TYPES], drift.NI_TYPES)]
            reads = names | reader.config(node, drift.reads(current.fabric, node, instances))
        found += drift.compare(node, drift.expected(current, node), drift.running(reads))
    return Drift(
        devices=nodes,
        findings=[DriftFinding(**vars(f)) for f in found],
        in_sync=not found,
    )


def main() -> None:
    fabric_common.serve(server, verifier, "fabric-ro")


if __name__ == "__main__":
    main()
