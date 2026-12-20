"""P1 schema and policy (Section 3.9): is this intent allowed on this fabric, before any device?

Conflicts are checked against sot/services/ and against what the leaves really hold, because a
service can exist on a switch that the SoT does not know. Each problem has a reason code; the
summary starts with the first one. EVI and the vxlan-interface index of a segment equal its VLAN,
so `vlan_in_use` covers them, and a route target follows from its VNI.
"""

from pathlib import Path

from pydantic import ValidationError

from vca import intent
from vca.checks.core import CheckResult, Reader, safe
from vca.device.lock import FabricLock
from vca.render.baseline import host_ports
from vca.sot import Sot, switch_roles

MAX_DEVICES = 3  # Section 3.16


def check_p1(raw: dict, sot: Sot, reader: Reader, lock_path: Path, leaves=None) -> CheckResult:
    return safe("P1", lambda: _p1(raw, sot, reader, Path(lock_path), leaves))


def _p1(raw: dict, sot: Sot, reader: Reader, lock_path: Path, leaves) -> CheckResult:
    try:
        wanted = intent.parse_intent(raw)
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        return _result([("invalid_intent", f"{where}: {first['msg']}")], {})
    roles = switch_roles(sot.fabric)
    compared: dict = {"sot_services": sorted(sot.services)}
    creates = getattr(wanted, "action", None) == "create"
    devices = {}
    if creates:
        chosen = leaves or [n for n, r in roles.items() if r == "leaf"]
        devices = {leaf: _device_view(reader, leaf) for leaf in chosen}
        compared["device_vnis"] = {n: sorted(d["vnis"]) for n, d in devices.items()}
        compared["device_instances"] = {n: sorted(d["instances"]) for n, d in devices.items()}
    problems = RULES[wanted.type](wanted, sot, roles, devices)
    held = FabricLock(lock_path).holder()
    if held:
        problems.append(("locked", f"change {held.get('change_id')} holds the fabric lock"))
    return _result(problems, compared)


def _result(problems: list[tuple[str, str]], compared: dict) -> CheckResult:
    reasons = list(dict.fromkeys(code for code, _ in problems))
    texts = [f"{code}: {text}" for code, text in problems]
    summary = texts[0] if texts else "P1 passed: the intent fits the fabric and the SoT"
    evidence = {"reasons": reasons, "problems": texts, "compared": compared}
    return CheckResult(id="P1", status="fail" if problems else "pass", summary=summary,
                       evidence=evidence)  # fmt: skip


def _device_view(reader: Reader, leaf: str) -> dict:
    """VNIs, vxlan-interface indexes, MAC-VRF names and their route targets on one leaf."""
    vnis, indexes, instances, rts = {}, set(), set(), {}
    for e in reader.read(leaf, "vxlan_interfaces"):
        indexes.add(int(e.keys["index"]))
        vni = (e.value.get("ingress") or {}).get("vni")
        if vni is not None:
            vnis[int(vni)] = int(e.keys["index"])
    for e in reader.read(leaf, "mac_vrfs"):
        instances.add(e.keys["name"])
        for bgp in (e.value.get("protocols") or {}).get("bgp-vpn", {}).get("bgp-instance", []):
            for rt in (bgp.get("route-target") or {}).values():
                if isinstance(rt, str) and rt.startswith("target:"):
                    rts.setdefault(rt, e.keys["name"])
    return {"vnis": vnis, "indexes": indexes, "instances": instances, "rts": rts}


def _port(fabric: dict, roles: dict, device: str, port: str) -> list[tuple[str, str]]:
    if roles.get(device) != "leaf":
        return [("not_a_leaf", f"{device} is not a leaf")]
    uplinks = {
        end.split(":", 1)[1]
        for link in fabric["links"]
        if link["purpose"] == "underlay"
        for end in (link["a"], link["b"])
        if end.split(":", 1)[0] == device
    }
    if port in uplinks:
        return [("uplink_port", f"{device} {port} is a fabric uplink")]
    if port not in host_ports(fabric, device):
        return [("not_a_host_port", f"{device} {port} is not a host port")]
    return []


def _segments(sot: Sot) -> dict:
    return {n: s for n, s in sot.services.items() if s.type == "l2_segment"}


def _tenants(sot: Sot) -> dict:
    return {n: s for n, s in sot.services.items() if s.type == "l3_tenant"}


def _tenant_of(sot: Sot, segment: str) -> str | None:
    return next((n for n, t in _tenants(sot).items() if segment in t.segments), None)


def _vni_users(sot: Sot) -> dict[int, str]:
    users = {s.vni: n for n, s in _segments(sot).items()}
    return users | {t.l3_vni: n for n, t in _tenants(sot).items()}


def _taken(name, kind_vrf, index, vni, sot, devices, index_owners) -> list[tuple[str, str]]:
    """name, vxlan-interface index, VNI and route target conflicts for a new service."""
    found = []
    if name in sot.services:
        found.append(("name_in_use", f"{name} already exists in the SoT"))
    for leaf, d in devices.items():
        if kind_vrf in d["instances"]:
            found.append(("name_in_use", f"{kind_vrf} already exists on {leaf}"))
    if index in index_owners:
        found.append(
            ("vlan_in_use", f"vxlan-interface index {index} is used by {index_owners[index]}")
        )
    for leaf, d in devices.items():
        if index in d["indexes"]:
            found.append(("vlan_in_use", f"vxlan-interface index {index} exists on {leaf}"))
    if vni in _vni_users(sot):
        found.append(("vni_in_use", f"VNI {vni} is used by {_vni_users(sot)[vni]}"))
    for leaf, d in devices.items():
        if vni in d["vnis"]:
            found.append(("vni_in_use", f"VNI {vni} exists on {leaf}"))
    rt = intent.route_target(sot.fabric["overlay"]["asn"], vni)
    for leaf, d in devices.items():
        if rt in d["rts"]:
            found.append(("rt_in_use", f"{rt} is already on {leaf} {d['rts'][rt]}"))
    return found


def _l2_segment(wanted, sot, roles, devices):
    segments = _segments(sot)
    if wanted.action == "delete":
        current = segments.get(wanted.name)
        if current is None:
            return [("no_such_service", f"no segment named {wanted.name}")]
        found = []
        if current.vlan != wanted.vlan:
            found.append(("wrong_vlan", f"{wanted.name} is vlan {current.vlan}, not {wanted.vlan}"))
        tenant = _tenant_of(sot, wanted.name)
        if tenant:
            found.append(("segment_in_tenant", f"{tenant} still uses {wanted.name}"))
        return found
    found = []
    for m in wanted.members:
        found += _port(sot.fabric, roles, m.device, m.port)
    owners = {s.vlan: n for n, s in segments.items()}
    owners |= {intent.l3_index(t.l3_vni): n for n, t in _tenants(sot).items()}
    found += _taken(wanted.name, intent.mac_vrf(wanted.name), wanted.vlan, wanted.vni, sot,
                    devices, owners)  # fmt: skip
    # name_in_use first, then the ports, as an operator reads the request.
    return sorted(found, key=lambda p: p[0] != "name_in_use")


def _l3_tenant(wanted, sot, roles, devices):
    if wanted.action == "delete":
        if wanted.name not in _tenants(sot):
            return [("no_such_service", f"no tenant named {wanted.name}")]
        return []
    found, segments, leaves = [], _segments(sot), set()
    for name in wanted.segments:
        if name not in segments:
            found.append(("no_such_service", f"no segment named {name}"))
            continue
        tenant = _tenant_of(sot, name)
        if tenant:
            found.append(("segment_in_tenant", f"{name} already belongs to {tenant}"))
        leaves |= {m.device for m in segments[name].members} | set(sot.placement.get(name, []))
    index = intent.l3_index(wanted.l3_vni)
    owners = {s.vlan: n for n, s in segments.items()}  # another tenant's index means the same VNI
    found += _taken(wanted.name, intent.ip_vrf(wanted.name), index, wanted.l3_vni, sot, devices,
                    owners)  # fmt: skip
    if len(leaves) > MAX_DEVICES:
        found.append(("too_many_devices", f"{len(leaves)} leaves, at most {MAX_DEVICES}"))
    return sorted(found, key=lambda p: p[0] != "name_in_use")


def _port_change(wanted, sot, roles, devices):
    seg = _segments(sot).get(wanted.segment)
    if seg is None:
        return [("no_such_service", f"no segment named {wanted.segment}")]
    found = _port(sot.fabric, roles, wanted.device, wanted.port)
    member = any(m.device == wanted.device and m.port == wanted.port for m in seg.members)
    where = f"{wanted.device} {wanted.port}"
    if wanted.type == "port_attach" and member:
        found.append(("already_member", f"{where} is already in {seg.name}"))
    if wanted.type == "port_detach":
        if not member:
            found.append(("not_a_member", f"{where} is not in {seg.name}"))
        elif len(seg.members) == 1:
            found.append(("last_port", f"{where} is the last port of {seg.name}; delete it"))
    return found


def _spine(wanted, sot, roles, devices):
    if roles.get(wanted.spine) != "spine":
        return [("not_a_spine", f"{wanted.spine} is not a spine")]
    return []


def _unsupported(wanted, sot, roles, devices):
    return [("unsupported_intent", f"{wanted.type} is the stretch goal and not built yet")]


RULES = {
    "l2_segment": _l2_segment,
    "l3_tenant": _l3_tenant,
    "port_attach": _port_change,
    "port_detach": _port_change,
    "spine_drain": _spine,
    "spine_undrain": _spine,
    "l3_out": _unsupported,
}
