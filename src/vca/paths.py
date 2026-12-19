"""Every SR Linux path pattern the code reads (Section 3.10), with the release it was proven on.

Each pattern comes from the 26.7.2 YANG and was read with `gnmic get` on a live 26.7.2 node before
any parser was written (docs/srl-notes.md). `vca-dev paths verify` reads them all on the lab again.
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class PathSpec:
    name: str
    pattern: str
    leaves: tuple[str, ...]
    roles: tuple[str, ...]  # switch roles that have this data
    baseline: bool  # has data on the baseline fabric, before any service exists
    note: str
    release: str = "26.7.2"
    config: bool = False  # read with GetRequest type CONFIG: configuration only, no state


SWITCHES = ("spine", "leaf")
ROUTE_KEYS = "[ipv4-prefix=*][route-type=*][route-owner=*][id=*][origin-network-instance=*]"

PATHS = [
    PathSpec(
        "bgp_neighbors",
        "/network-instance[name=default]/protocols/bgp/neighbor[peer-address=*]",
        (
            "peer-group",
            "session-state",
            "last-state",
            "last-established",
            "established-transitions",
        ),
        SWITCHES,
        True,
        "C2 sessions and C7 flaps; last-established is RFC 3339",
    ),
    PathSpec(
        "interfaces",
        "/interface[name=*]/oper-state",
        (),
        SWITCHES,
        True,
        "uplink and host port state; Get answers at the root with every interface",
    ),
    PathSpec(
        "default_routes",
        f"/network-instance[name=default]/route-table/ipv4-unicast/route{ROUTE_KEYS}",
        ("active", "next-hop-group"),
        SWITCHES,
        True,
        "underlay loopbacks; five keys, route-type is module-qualified (srl_nokia-common:bgp)",
    ),
    PathSpec(
        "next_hop_groups",
        "/network-instance[name=default]/route-table/next-hop-group[index=*]",
        ("next-hop",),
        SWITCHES,
        True,
        "ECMP: next-hop count of a route's next-hop-group",
    ),
    PathSpec(
        "mac_vrfs",
        "/network-instance[name=mac-*]",
        ("oper-state",),
        ("leaf",),
        False,
        "C1 and C3; the glob on name works, no MAC-VRF exists on the baseline",
    ),
    PathSpec(
        "vxlan_interfaces",
        "/tunnel-interface[name=vxlan1]/vxlan-interface[index=*]",
        ("type", "ingress"),
        ("leaf",),
        False,
        "P1; the VNIs actually configured on a leaf, whatever the SoT says",
    ),
    PathSpec(
        "ni_config",
        "/network-instance[name=*]",
        (),
        SWITCHES,
        True,
        "C7; configuration of every network instance, hashed per instance",
        config=True,
    ),
    PathSpec(
        "imet",
        "/tunnel-interface[name=vxlan1]/vxlan-interface[index=*]/bridge-table"
        "/multicast-destinations/destination[vtep=*][vni=*]",
        ("not-programmed-reason",),
        ("leaf",),
        False,
        "C3 IMET; two keys, vtep and vni",
    ),
    PathSpec(
        "mac_table",
        "/network-instance[name=mac-*]/bridge-table/mac-table/mac[address=*]",
        ("type", "destination"),
        ("leaf",),
        False,
        "C5; type evpn for remote MACs, learnt for local",
    ),
    PathSpec(
        "ipvrf_routes",
        f"/network-instance[name=ipvrf-*]/route-table/ipv4-unicast/route{ROUTE_KEYS}",
        ("active",),
        ("leaf",),
        False,
        "C6; filter ipv4-prefix in code or in the pattern",
    ),
    PathSpec(
        "commits",
        "/system/configuration/commit[id=*]",
        ("status", "started", "ended", "username"),
        SWITCHES,
        True,
        "reconciliation and C7; status includes unconfirmed and reverting",
    ),
    PathSpec(
        "last_change",
        "/system/configuration/last-change",
        (),
        SWITCHES,
        True,
        "C7; RFC 3339",
    ),
]

_BY_NAME = {spec.name: spec for spec in PATHS}


def by_name(name: str) -> PathSpec:
    if name not in _BY_NAME:
        raise KeyError(f"no path pattern named {name!r}")
    return _BY_NAME[name]
