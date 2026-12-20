"""Service renderer (Section 3.8): a pure function of (intent, source of truth) to a ChangeSet.

Creates are `update` on the service subtrees, deletes are `delete` on the same subtrees, and nothing
is ever replaced above a service subtree. Deletes and port changes read the live service from
sot/services/, so they remove what is really there. The payload shapes were proven on SR Linux
26.7.2: they validate, and h1 to h2, h3 to h4 and h1 to h3 ping once applied.
"""

from collections.abc import Mapping

from vca.changeset import ChangeSet
from vca.intent import (
    L2Segment,
    L3Tenant,
    PortAttach,
    PortDetach,
    SpineDrain,
    SpineUndrain,
    ip_vrf,
    l2_evi,
    l3_index,
    mac_vrf,
    route_target,
)
from vca.sot import Sot, switch_roles

FAULTS = ("rt_mismatch", "touch_underlay", "bad_vni")
BAD_VNI = 16777216
RT_MISMATCH_OFFSET = 1_000_000
RT_MISMATCH_DEVICE = "leaf2"
BGP_GROUPS = ("underlay", "overlay")
VXLAN = "/tunnel-interface[name=vxlan1]/vxlan-interface[index={}]"
SUBIF = "/interface[name={}]/subinterface[index={}]"
NI = "/network-instance[name={}]"


class RenderError(ValueError):
    """The intent cannot be rendered against this source of truth."""


def fault_from_env(environ: Mapping[str, str]) -> str | None:
    """The demo fault switch, refused unless VCA_LAB_FAULTS=1 says this is the lab."""
    fault = environ.get("VCA_FAULT")
    if not fault:
        return None
    if fault not in FAULTS:
        raise RenderError(f"unknown fault {fault!r}, expected one of {', '.join(FAULTS)}")
    if environ.get("VCA_LAB_FAULTS") != "1":
        raise RenderError("fault switches are refused unless VCA_LAB_FAULTS=1")
    return fault


def _op(device: str, path: str, value: object = None) -> dict:
    action = "delete" if value is None else "update"
    return {"device": device, "op": action, "path": path, "value": value}


def _delete(device: str, path: str) -> dict:
    return _op(device, path)


def _need_role(sot: Sot, device: str, role: str) -> None:
    if switch_roles(sot.fabric).get(device) != role:
        raise RenderError(f"{device} is not a {role}")


def _segment(sot: Sot, name: str) -> L2Segment:
    found = sot.services.get(name)
    if not isinstance(found, L2Segment):
        raise RenderError(f"no segment named {name}")
    return found


def _ports(segment: L2Segment) -> dict[str, list[str]]:
    by_device: dict[str, list[str]] = {}
    for m in segment.members:
        by_device.setdefault(m.device, []).append(m.port)
    return {device: sorted(ports) for device, ports in sorted(by_device.items())}


def _hosting(sot: Sot, seg: L2Segment) -> dict[str, list[str]]:
    """Every leaf that holds the segment's MAC-VRF, with its member ports there (maybe none)."""
    ports = _ports(seg)
    devices = set(sot.placement.get(seg.name, [])) | set(ports)
    return {device: ports.get(device, []) for device in sorted(devices)}


def _evpn(vxlan: str, evi: int, rt: str) -> dict:
    return {
        "bgp-evpn": {
            "bgp-instance": [
                {"id": 1, "admin-state": "enable", "vxlan-interface": vxlan, "evi": evi, "ecmp": 2}
            ]
        },
        "bgp-vpn": {
            "bgp-instance": [{"id": 1, "route-target": {"export-rt": rt, "import-rt": rt}}]
        },
    }


def _l2_device(device: str, ports: list[str], seg: L2Segment, vni: int, rt: str) -> list[dict]:
    vlan = seg.vlan
    subif = {
        "type": "bridged",
        "admin-state": "enable",
        "vlan": {"encap": {"single-tagged": {"vlan-id": vlan}}},
    }
    vxlan = {
        "type": "bridged",
        "ingress": {"vni": vni},
        "egress": {"source-ip": "use-system-ipv4-address"},
    }
    mac = {
        "type": "mac-vrf",
        "admin-state": "enable",
        "interface": [{"name": f"{port}.{vlan}"} for port in ports],
        "vxlan-interface": [{"name": f"vxlan1.{vlan}"}],
        "protocols": _evpn(f"vxlan1.{vlan}", l2_evi(seg), rt),
    }
    return [
        *(_op(device, SUBIF.format(port, vlan), subif) for port in ports),
        _op(device, VXLAN.format(vlan), vxlan),
        _op(device, NI.format(mac_vrf(seg.name)), mac),
    ]


def _l2_segment(intent: L2Segment, sot: Sot, fault: str | None) -> list[dict]:
    if intent.action == "delete":
        return _l2_delete(intent, sot)
    if intent.name in sot.services:
        raise RenderError(f"{intent.name} already exists")
    asn = sot.fabric["overlay"]["asn"]
    vni = BAD_VNI if fault == "bad_vni" else intent.vni
    ops = []
    # A new name has no placement, so this is its members; drift re-renders a live segment as a
    # create and needs the leaves a detach left holding it (S08).
    for device, ports in _hosting(sot, intent).items():
        _need_role(sot, device, "leaf")
        rt_vni = (
            vni + RT_MISMATCH_OFFSET
            if fault == "rt_mismatch" and device == RT_MISMATCH_DEVICE
            else vni
        )
        ops += _l2_device(device, ports, intent, vni, route_target(asn, rt_vni))
    return ops


def _l2_delete(intent: L2Segment, sot: Sot) -> list[dict]:
    if not isinstance(sot.services.get(intent.name), L2Segment):
        raise RenderError(f"no service named {intent.name}")
    live = sot.services[intent.name]
    if intent.vlan != live.vlan:
        raise RenderError(f"the delete names vlan {intent.vlan} but {live.name} has {live.vlan}")
    for other in sot.services.values():
        if isinstance(other, L3Tenant) and live.name in other.segments:
            raise RenderError(f"{other.name} still uses {live.name}; delete the tenant first")
    ops = []
    for device, ports in _hosting(sot, live).items():
        ops += [_delete(device, SUBIF.format(port, live.vlan)) for port in ports]
        ops += [
            _delete(device, VXLAN.format(live.vlan)),
            _delete(device, NI.format(mac_vrf(live.name))),
        ]
    return ops


def _tenant_layout(tenant: L3Tenant, sot: Sot) -> dict[str, list[L2Segment]]:
    """Member leaf to the tenant's segments present on it, in VLAN order."""
    layout: dict[str, list[L2Segment]] = {}
    for seg in sorted((_segment(sot, name) for name in tenant.segments), key=lambda s: s.vlan):
        for device in _hosting(sot, seg):
            layout.setdefault(device, []).append(seg)
    return dict(sorted(layout.items()))


def _l3_tenant(intent: L3Tenant, sot: Sot, fault: str | None) -> list[dict]:
    if intent.action == "delete":
        live = sot.services.get(intent.name)
        if not isinstance(live, L3Tenant):
            raise RenderError(f"no service named {intent.name}")
        return _l3_delete(live, sot)
    if intent.name in sot.services:
        raise RenderError(f"{intent.name} already exists")
    asn = sot.fabric["overlay"]["asn"]
    index = l3_index(intent.l3_vni)
    ops = []
    for device, segments in _tenant_layout(intent, sot).items():
        for seg in segments:
            irb = {
                "admin-state": "enable",
                "anycast-gw": {},
                "ipv4": {
                    "admin-state": "enable",
                    "address": [{"ip-prefix": str(intent.gateways[seg.name]), "anycast-gw": True}],
                    "arp": {
                        "learn-unsolicited": True,
                        "host-route": {"populate": [{"route-type": "dynamic"}]},
                        "evpn": {"advertise": [{"route-type": "dynamic"}]},
                    },
                },
            }
            ops.append(_op(device, SUBIF.format("irb0", seg.vlan), irb))
            ops.append(
                _op(device, f"{NI.format(mac_vrf(seg.name))}/interface[name=irb0.{seg.vlan}]", {})
            )
        vxlan = {
            "type": "routed",
            "ingress": {"vni": intent.l3_vni},
            "egress": {"source-ip": "use-system-ipv4-address"},
        }
        vrf = {
            "type": "ip-vrf",
            "admin-state": "enable",
            "interface": [{"name": f"irb0.{seg.vlan}"} for seg in segments],
            "vxlan-interface": [{"name": f"vxlan1.{index}"}],
            "protocols": _evpn(f"vxlan1.{index}", index, route_target(asn, intent.l3_vni)),
        }
        ops += [
            _op(device, VXLAN.format(index), vxlan),
            _op(device, NI.format(ip_vrf(intent.name)), vrf),
        ]
    return ops


def _l3_delete(live: L3Tenant, sot: Sot) -> list[dict]:
    index = l3_index(live.l3_vni)
    ops = []
    for device, segments in _tenant_layout(live, sot).items():
        for seg in segments:
            ops.append(_delete(device, SUBIF.format("irb0", seg.vlan)))
            ops.append(
                _delete(device, f"{NI.format(mac_vrf(seg.name))}/interface[name=irb0.{seg.vlan}]")
            )
        ops += [_delete(device, VXLAN.format(index)), _delete(device, NI.format(ip_vrf(live.name)))]
    return ops


def _port_attach(intent: PortAttach, sot: Sot, fault: str | None) -> list[dict]:
    seg = _segment(sot, intent.segment)
    _need_role(sot, intent.device, "leaf")
    hosting = _hosting(sot, seg)
    if intent.port in hosting.get(intent.device, []):
        raise RenderError(f"{intent.port} on {intent.device} is already a member of {seg.name}")
    if intent.device not in hosting:
        asn = sot.fabric["overlay"]["asn"]
        return _l2_device(intent.device, [intent.port], seg, seg.vni, route_target(asn, seg.vni))
    subif = {
        "type": "bridged",
        "admin-state": "enable",
        "vlan": {"encap": {"single-tagged": {"vlan-id": seg.vlan}}},
    }
    member = f"{NI.format(mac_vrf(seg.name))}/interface[name={intent.port}.{seg.vlan}]"
    return [
        _op(intent.device, SUBIF.format(intent.port, seg.vlan), subif),
        _op(intent.device, member, {}),
    ]


def _port_detach(intent: PortDetach, sot: Sot, fault: str | None) -> list[dict]:
    seg = _segment(sot, intent.segment)
    if intent.port not in _ports(seg).get(intent.device, []):
        raise RenderError(f"{intent.port} on {intent.device} is not a member of {seg.name}")
    if len(seg.members) == 1:
        raise RenderError(f"{intent.port} is the last port of {seg.name}; delete the segment")
    member = f"{NI.format(mac_vrf(seg.name))}/interface[name={intent.port}.{seg.vlan}]"
    return [
        _delete(intent.device, SUBIF.format(intent.port, seg.vlan)),
        _delete(intent.device, member),
    ]


def _drain(intent: SpineDrain | SpineUndrain, sot: Sot, fault: str | None) -> list[dict]:
    _need_role(sot, intent.spine, "spine")
    state = "disable" if isinstance(intent, SpineDrain) else "enable"
    group = NI.format("default") + "/protocols/bgp/group[group-name={}]/admin-state"
    return [_op(intent.spine, group.format(name), state) for name in BGP_GROUPS]


def _not_built(intent, sot: Sot, fault: str | None) -> list[dict]:
    raise RenderError("l3_out (wan-out) is the stretch goal and is not built")


_RENDERERS = {
    "l2_segment": _l2_segment,
    "l3_tenant": _l3_tenant,
    "port_attach": _port_attach,
    "port_detach": _port_detach,
    "spine_drain": _drain,
    "spine_undrain": _drain,
    "l3_out": _not_built,
}


def render(intent, sot: Sot, fault: str | None = None) -> ChangeSet:
    if fault is not None and fault not in FAULTS:
        raise RenderError(f"unknown fault {fault!r}")
    ops = _RENDERERS[intent.type](intent, sot, fault)
    if fault == "touch_underlay" and ops:
        device = min(op["device"] for op in ops)
        statement = {
            "match": {"prefix": {"prefix-set": "loopbacks"}},
            "action": {"policy-result": "accept"},
        }
        path = "/routing-policy/policy[name=export-loopbacks]/statement[name=99]"
        ops.append(_op(device, path, statement))
    return ChangeSet.of(ops)
