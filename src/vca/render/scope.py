"""The diff-scope guard, P3 (Section 3.8): every line a device's own diff changes must fall under a
prefix the intent allows on that device, and a device outside the change may change nothing.

The allowed prefixes are derived here from the intent and the source of truth, apart from the
renderer, because the verifier does not trust the renderer. Device diffs are SR Linux CLI text
(JSON-RPC `diff`, `output-format text`); paths are compared as CLI tokens such as `interface irb0`.
"""

from fnmatch import fnmatchcase

from vca.device.pathparse import elements
from vca.intent import L2Segment, L3Tenant, ip_vrf, l3_index, mac_vrf
from vca.sot import Sot

Tokens = tuple[str, ...]
VXLAN = "/tunnel-interface[name=vxlan1]/vxlan-interface[index={}]"
SUBIF = "/interface[name={}]/subinterface[index={}]"
NI = "/network-instance[name={}]"
BGP_GROUP = "/network-instance[name=default]/protocols/bgp/group[group-name={}]/admin-state"


class ScopeError(ValueError):
    pass


def diff_changes(text: str) -> list[tuple[Tokens, bool]]:
    """Each added or removed line as (CLI token path, structural). Structural lines open a
    container or list entry; closing braces carry no meaning (the device marks them unevenly)."""
    changes: list[tuple[Tokens, bool]] = []
    stack: list[tuple[int, str, str]] = []  # (indent, token, "block" or "leaf-list")
    for raw in text.splitlines():
        if not raw.strip():
            continue
        marker, body = raw[0], raw[1:]
        line = body.strip().replace('"', "")
        indent = len(body) - len(body.lstrip())
        if line in ("}", "]"):
            continue
        while stack and stack[-1][0] >= indent:
            stack.pop()
        path = tuple(token for _, token, _ in stack)
        changed = marker in "+-"
        if stack and stack[-1][2] == "leaf-list":
            if changed:
                changes.append((path, False))
        elif line.endswith(("{", "[")):
            token = line[:-1].strip()
            if changed:
                changes.append((path + (token,), line.endswith("{")))
            stack.append((indent, token, "block" if line.endswith("{") else "leaf-list"))
        elif changed:
            changes.append((path + (line.split()[0],), False))
    return changes


def tokens(path: str) -> Tokens:
    """A gNMI path as CLI tokens: /interface[name=irb0]/subinterface[index=1] -> interface irb0,
    subinterface 1."""
    return tuple(" ".join([name, *keys.values()]) for name, keys in elements(path))


def _segment(sot: Sot, name: str) -> L2Segment:
    found = sot.services.get(name)
    if not isinstance(found, L2Segment):
        raise ScopeError(f"no segment named {name}")
    return found


def _hosting(sot: Sot, seg: L2Segment) -> dict[str, list[str]]:
    ports: dict[str, list[str]] = {}
    for m in seg.members:
        ports.setdefault(m.device, []).append(m.port)
    for device in sot.placement.get(seg.name, []):
        ports.setdefault(device, [])
    return ports


def _l2(ports_by_device: dict[str, list[str]], seg_name: str, vlan: int) -> dict[str, list[str]]:
    return {
        device: [
            *(SUBIF.format(p, vlan) for p in ports),
            VXLAN.format(vlan),
            NI.format(mac_vrf(seg_name)),
        ]
        for device, ports in ports_by_device.items()
    }


def allowed_prefixes(intent, sot: Sot) -> dict[str, list[str]]:
    """Device to the path prefixes the intent may change there (Section 3.8 table)."""
    kind = intent.type
    if kind == "l2_segment":
        if intent.action == "create":
            ports: dict[str, list[str]] = {}
            for m in intent.members:
                ports.setdefault(m.device, []).append(m.port)
            return _l2(ports, intent.name, intent.vlan)
        live = _segment(sot, intent.name)
        return _l2(_hosting(sot, live), live.name, live.vlan)
    if kind in ("port_attach", "port_detach"):
        seg = _segment(sot, intent.segment)
        return _l2({intent.device: [intent.port]}, seg.name, seg.vlan)
    if kind == "l3_tenant":
        tenant = sot.services.get(intent.name) if intent.action == "delete" else intent
        tenant = tenant if isinstance(tenant, L3Tenant) else intent
        index = l3_index(tenant.l3_vni)
        allowed: dict[str, list[str]] = {}
        for name in tenant.segments:
            seg = _segment(sot, name)
            for device in _hosting(sot, seg):
                allowed.setdefault(device, [VXLAN.format(index), NI.format(ip_vrf(tenant.name))])
                allowed[device] += [
                    SUBIF.format("irb0", seg.vlan),
                    f"{NI.format(mac_vrf(seg.name))}/interface[name=irb0.{seg.vlan}]",
                ]
        return allowed
    if kind in ("spine_drain", "spine_undrain"):
        return {intent.spine: [BGP_GROUP.format("underlay"), BGP_GROUP.format("overlay")]}
    if kind == "l3_out":
        tenant_ni = NI.format(ip_vrf(intent.tenant))
        return {
            intent.device: [
                SUBIF.format(intent.port, 0),
                f"{tenant_ni}/protocols/bgp",
                f"{tenant_ni}/interface[name={intent.port}.0]",
                "/routing-policy/policy[name=wan-*]",
            ]
        }
    raise ScopeError(f"no scope rule for intent type {kind}")


def _within(change: Tokens, structural: bool, prefix: Tokens) -> bool:
    if len(change) >= len(prefix):
        return all(fnmatchcase(c, p) for c, p in zip(change, prefix, strict=False))
    # Opening an ancestor of an allowed subtree (such as a new `interface irb0`) changes nothing
    # by itself; whatever it holds is checked line by line.
    return structural and all(fnmatchcase(c, p) for c, p in zip(change, prefix, strict=False))


def check_scope(intent, device_diffs: dict[str, str], sot: Sot) -> list[str]:
    """Violations as "device: path" lines; empty means the change stays in scope."""
    try:
        allowed = {d: [tokens(p) for p in ps] for d, ps in allowed_prefixes(intent, sot).items()}
    except ScopeError as e:
        return [str(e)]
    violations = []
    for device, text in sorted(device_diffs.items()):
        changes = diff_changes(text)
        if device not in allowed:
            if changes:
                violations.append(f"{device}: not part of this change but its diff changes config")
            continue
        for change, structural in changes:
            if not any(_within(change, structural, p) for p in allowed[device]):
                violations.append(f"{device}: {' / '.join(change)}")
    return violations
