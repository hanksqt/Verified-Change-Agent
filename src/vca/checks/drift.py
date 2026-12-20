"""Drift: config on a switch that the source of truth does not explain (S16).

Both sides become flat maps of leaf path to value and are compared exactly, both ways. The expected
side is the baseline (host ports enabled and tagged, nothing else VCA manages) plus every service in
sot/services/ rendered as a create. The running side is a gNMI Get as vca-ro, which returns only
configured leaves (reset relies on the same). This replaces the JSON-RPC diff the spec names, which
vca-ro may not run (decision 30).
"""

import json
from dataclasses import dataclass

from vca.device.values import strip_modules
from vca.render import services
from vca.render.baseline import host_ports
from vca.sot import Sot

NI_TYPES = "/network-instance[name=*]/type"
GROUPS = "/network-instance[name=default]/protocols/bgp/group[group-name=*]/admin-state"
# Reset and service deletes leave these as empty entries (decision 50); they configure nothing.
EMPTY_OK = ("/interface[name=irb0]", "/tunnel-interface[name=vxlan1]")
KEEP = ("default", "mgmt")  # the underlay and hard rule 6; neither is VCA's to manage
HOST_PORT = {"admin-state": "enable", "vlan-tagging": True}
# The key leaf of each YANG list VCA writes; an unknown list is keyed by its whole entry.
LIST_KEYS = ("name", "index", "id", "group-name", "peer-address", "afi-safi-name", "ip-prefix")
ORDER = {"l2_segment": 0, "l3_tenant": 1}  # a tenant renders over its segments


@dataclass(frozen=True)
class Finding:
    device: str
    path: str
    change: str  # added: only on the switch; removed: only in the SoT; changed: both, different
    expected: object
    running: object


def reads(fabric: dict, node: str, instances: list[str]) -> list[str]:
    """The paths drift reads on one switch, given its network-instance names."""
    paths = [f"/interface[name={p}]" for p in host_ports(fabric, node)]
    paths += ["/interface[name=irb0]", "/tunnel-interface[name=vxlan1]", GROUPS]
    return paths + [f"/network-instance[name={n}]" for n in instances if n not in KEEP]


def _bare(element: str) -> str:
    return element.split(":", 1)[1] if ":" in element.split("[", 1)[0] else element


def _path(device_path: str) -> str:
    """`/srl_nokia-interfaces:interface[name=x]/...` as `/interface[name=x]/...`."""
    if device_path == "/":
        return ""
    elements, depth, part = [], 0, ""
    for char in device_path.strip("/"):
        depth += char == "["
        depth -= char == "]"
        if char == "/" and depth == 0:
            elements.append(part)
            part = ""
        else:
            part += char
    return "".join(f"/{_bare(e)}" for e in elements + [part])


def _scalar(value: object) -> object:
    if isinstance(value, str) and value.startswith("srl_nokia-") and ":" in value:
        return value.split(":", 1)[1]  # an identityref; a route target has no srl_nokia- prefix
    return value


def _own_key(prefix: str) -> str | None:
    """`name` for a path that ends in `[name=...]`: the entry's own key is in the path already."""
    if not prefix.endswith("]"):
        return None
    inside = prefix.rsplit("[", 1)[1]
    return inside.split("=", 1)[0] if "=" in inside else None


def _flat(value: object, prefix: str, out: dict[str, object]) -> dict[str, object]:
    if isinstance(value, dict):
        key = _own_key(prefix)
        inner = {k: v for k, v in value.items() if k != key}
        if key and not inner:
            out[prefix] = {}  # a list entry that is only its key, as an op or as a read
        for name, item in inner.items():
            _flat(item, f"{prefix}/{name}", out)
    elif isinstance(value, list) and value and all(isinstance(v, dict) for v in value):
        for entry in value:
            key = next((k for k in LIST_KEYS if k in entry), None)
            name = f"{key}={entry[key]}" if key else json.dumps(entry, sort_keys=True)
            _flat(entry, f"{prefix}[{name}]", out)
    elif isinstance(value, list):
        if value:  # an empty list configures nothing
            out[prefix] = sorted(_scalar(v) for v in value)
    else:
        out[prefix] = _scalar(value)
    return out


def expected(current: Sot, node: str) -> dict[str, object]:
    """Leaf path to value for what VCA manages on `node`, from the SoT alone."""
    state = "disable" if node in current.drained else "enable"
    leaves: dict[str, object] = {GROUPS.replace("*", g): state for g in services.BGP_GROUPS}
    for port in host_ports(current.fabric, node):
        _flat(HOST_PORT, f"/interface[name={port}]", leaves)
    built = Sot(current.fabric, current.baseline, {}, current.placement, current.drained)
    for name, service in sorted(current.services.items(), key=lambda s: (ORDER[s[1].type], s[0])):
        created = service.model_copy(update={"action": "create"})
        for op in services.render(created, built).ops:
            if op.device != node:
                continue
            if op.op != "update":  # merging below is right only for updates
                raise ValueError(f"a create rendered {op.op} {op.path}; drift cannot follow it")
            _flat(strip_modules(op.value), op.path, leaves)
        built = Sot(built.fabric, built.baseline, built.services | {name: service}, built.placement,
                    built.drained)  # fmt: skip
    return leaves


def running(snapshot: dict[str, list]) -> dict[str, object]:
    """Leaf path to value for what `reads` returned."""
    leaves: dict[str, object] = {}
    for path, updates in snapshot.items():
        for device_path, value in updates:
            if path == GROUPS:  # an absent admin-state is the default, enable
                for group in strip_modules(value).get("group", []):
                    leaves[GROUPS.replace("*", group["group-name"])] = group.get(
                        "admin-state", "enable"
                    )
            elif path != NI_TYPES:
                _flat(strip_modules(value), _path(device_path), leaves)
    return {k: v for k, v in leaves.items() if not (k in EMPTY_OK and v == {})}


def compare(node: str, wanted: dict[str, object], found: dict[str, object]) -> list[Finding]:
    """Every leaf that differs, sorted by path. sot/ does not record drains, so a spine left
    drained is drift too."""
    result = []
    for path in sorted(set(wanted) | set(found)):
        if path not in found:
            result.append(Finding(node, path, "removed", wanted[path], None))
        elif path not in wanted:
            result.append(Finding(node, path, "added", None, found[path]))
        elif wanted[path] != found[path]:
            result.append(Finding(node, path, "changed", wanted[path], found[path]))
    return result
