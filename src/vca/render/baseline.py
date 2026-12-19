"""Baseline startup configs (Section 3.5).

SR Linux `set /` lines per switch and an FRR config for wan1. Line order and wording follow the
goldens in tests/fixtures/startup/, which were validated on a 26.7.2 node.
"""

import ipaddress
import re

from vca.sot import Sot, switch_roles

SAFE_PASSWORD = re.compile(r"^[A-Za-z0-9]+$")


def render_startup(sot: Sot, passwords: dict[str, str]) -> dict[str, str]:
    """File name (`<node>.cli`, `<wan>.conf`) to file text."""
    for user in sot.baseline["users"]:
        # Only letters and digits, so a password never needs CLI quoting. Never echo the value.
        if not SAFE_PASSWORD.match(passwords.get(user, "")):
            raise ValueError(f"missing or unusable password for user {user}")
    fabric = sot.fabric
    roles = switch_roles(fabric)
    spines = [name for name, role in roles.items() if role == "spine"]
    leaves = [name for name, role in roles.items() if role == "leaf"]
    files = {}
    for name in spines + leaves:
        lines = _srl_lines(sot, passwords, name, name in spines, spines, leaves)
        files[f"{name}.cli"] = "".join(f"set / {line}\n" for line in lines)
    wan = sot.baseline["wan"]["device"]
    files[f"{wan}.conf"] = _frr_config(sot)
    return files


def _dev(endpoint: str) -> str:
    return endpoint.split(":", 1)[0]


def _ifname(endpoint: str) -> str:
    return endpoint.split(":", 1)[1]


def _addr(prefix: str) -> str:
    return str(ipaddress.IPv4Interface(prefix).ip)


def host_ports(fabric: dict, name: str) -> list[str]:
    """The switch's host-facing ports (host and l3out links): `admin-state enable` and
    `vlan-tagging true` in the baseline, nothing else."""
    return [
        _ifname(link["a"])
        for link in fabric["links"]
        if link["purpose"] in ("host", "l3out") and _dev(link["a"]) == name
    ]


def _srl_lines(
    sot: Sot, passwords: dict, name: str, is_spine: bool, spines: list, leaves: list
) -> list[str]:
    fabric, base = sot.fabric, sot.baseline
    devices = fabric["devices"]
    me = devices[name]
    loopback = _addr(me["loopback"])
    links = fabric["links"]
    host_ports_ = host_ports(fabric, name)
    # (local interface, local address, peer address, peer device) for each uplink.
    uplinks = []
    for link in links:
        if link["purpose"] != "underlay":
            continue
        for mine, peer in (("a", "b"), ("b", "a")):
            if _dev(link[mine]) == name:
                uplinks.append(
                    (
                        _ifname(link[mine]),
                        link[f"{mine}_ip"],
                        _addr(link[f"{peer}_ip"]),
                        _dev(link[peer]),
                    )
                )

    out = []
    for port in host_ports_:
        out += [f"interface {port} admin-state enable", f"interface {port} vlan-tagging true"]
    for ifname, ip, _, _ in uplinks:
        sub = f"interface {ifname} subinterface 0"
        out += [
            f"interface {ifname} admin-state enable",
            f"{sub} admin-state enable",
            f"{sub} ip-mtu {base['uplink_ip_mtu']}",
            f"{sub} ipv4 admin-state enable",
            f"{sub} ipv4 address {ip}",
        ]
    out += [
        "interface system0 admin-state enable",
        "interface system0 subinterface 0 admin-state enable",
        "interface system0 subinterface 0 ipv4 admin-state enable",
        f"interface system0 subinterface 0 ipv4 address {me['loopback']}",
        "network-instance default type default",
        "network-instance default admin-state enable",
    ]
    out += [f"network-instance default interface {ifname}.0" for ifname, *_ in uplinks]
    out.append("network-instance default interface system0.0")

    for ps_name, ps in base["prefix_sets"].items():
        out.append(
            f"routing-policy prefix-set {ps_name} prefix {ps['prefix']}"
            f" mask-length-range {ps['mask_length_range']}"
        )
    for pol_name, pol in base["policies"].items():
        pol_path = f"routing-policy policy {pol_name}"
        out += [
            f"{pol_path} default-action policy-result reject",
            f"{pol_path} statement 10 match prefix prefix-set {pol['prefix_set']}",
            f"{pol_path} statement 10 action policy-result accept",
        ]

    bgp = "network-instance default protocols bgp"
    under = f"{bgp} group underlay"
    over = f"{bgp} group overlay"
    overlay_as = fabric["overlay"]["asn"]
    out += [
        f"{bgp} admin-state enable",
        f"{bgp} autonomous-system {me['asn']}",
        f"{bgp} router-id {loopback}",
        f"{bgp} afi-safi ipv4-unicast admin-state enable",
    ]
    if not is_spine:
        spine_asns = {devices[peer]["asn"] for *_, peer in uplinks}
        if len(spine_asns) != 1:
            raise ValueError(f"{name}: spines must share one AS, found {sorted(spine_asns)}")
        out += [
            f"{bgp} afi-safi ipv4-unicast multipath ebgp maximum-paths"
            f" {base['leaf_ebgp_maximum_paths']}",
            f"{under} peer-as {spine_asns.pop()}",
        ]
    group = base["groups"]["underlay"]
    out += [
        f"{under} export-policy [{group['export_policy']}]",
        f"{under} import-policy [{group['import_policy']}]",
        f"{over} peer-as {overlay_as}",
        f"{over} local-as as-number {overlay_as}",
        f"{over} afi-safi evpn admin-state enable",
        f"{over} afi-safi ipv4-unicast admin-state disable",
        f"{over} transport local-address {loopback}",
    ]
    if is_spine:
        out += [
            f"{over} route-reflector client true",
            f"{over} route-reflector cluster-id {fabric['overlay']['cluster_id']}",
        ]
    for _, _, peer_ip, peer in uplinks:
        out.append(f"{bgp} neighbor {peer_ip} peer-group underlay")
        if is_spine:
            out.append(f"{bgp} neighbor {peer_ip} peer-as {devices[peer]['asn']}")
    for peer in leaves if is_spine else spines:
        out.append(f"{bgp} neighbor {_addr(devices[peer]['loopback'])} peer-group overlay")
    if not is_spine:
        out.append(f"tunnel-interface {base['tunnel_interface']}")

    for role, spec in base["roles"].items():
        out.append(f"system aaa authorization role {role} services [{' '.join(spec['services'])}]")
    for role, spec in base["roles"].items():
        for rule in spec["rules"]:
            path = rule["path"] if rule["path"] == "/" else f'"{rule["path"]}"'
            out.append(f"system configuration role {role} rule {path} action {rule['action']}")
    for user, spec in base["users"].items():
        user_path = f"system aaa authentication user {user}"
        out.append(f"{user_path} password {passwords[user]} role [{spec['role']}]")
    return out


def _frr_config(sot: Sot) -> str:
    wan = sot.baseline["wan"]
    devices = sot.fabric["devices"]
    link = next(link for link in sot.fabric["links"] if link["id"] == wan["link"])
    mine, peer = ("a", "b") if _dev(link["a"]) == wan["device"] else ("b", "a")
    me = devices[wan["device"]]
    return (
        "frr defaults traditional\n!\n"
        f"interface {_ifname(link[mine])}\n ip address {link[f'{mine}_ip']}\nexit\n!\n"
        f"interface lo\n ip address {me['loopback']}\nexit\n!\n"
        f"ip route {wan['announce']} blackhole\n!\n"
        f"router bgp {me['asn']}\n"
        f" bgp router-id {_addr(me['loopback'])}\n"
        " no bgp ebgp-requires-policy\n"
        f" neighbor {_addr(link[f'{peer}_ip'])} remote-as {devices[_dev(link[peer])]['asn']}\n"
        " address-family ipv4 unicast\n"
        f"  network {wan['announce']}\n"
        " exit-address-family\n"
        "exit\n!\n"
    )
