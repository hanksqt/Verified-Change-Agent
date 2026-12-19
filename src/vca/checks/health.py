"""Fabric health that pre- and post-checks share: BGP sessions (P4, C2) and IMET routes (P4, C3)."""

import ipaddress

from vca.checks.core import Reader
from vca.sot import Sot, switch_roles


def _ip(prefix: str) -> str:
    return str(ipaddress.IPv4Interface(prefix).ip)


def _device(endpoint: str) -> str:
    return endpoint.split(":", 1)[0]


def expected_sessions(fabric: dict, node: str, members=None) -> dict[str, str]:
    """Peer address to peer switch for every underlay and overlay session `node` should have.

    Underlay: one eBGP session per uplink, to the far end's link address. Overlay: iBGP between
    loopbacks, leaves to every spine (the route reflectors). With members, only those switches.
    """
    roles = switch_roles(fabric, members)
    peers = {}
    for link in fabric["links"]:
        a, b = _device(link["a"]), _device(link["b"])
        if link["purpose"] != "underlay" or a not in roles or b not in roles:
            continue
        if a == node:
            peers[_ip(link["b_ip"])] = b
        if b == node:
            peers[_ip(link["a_ip"])] = a
    other = "leaf" if roles.get(node) == "spine" else "spine"
    for name, role in roles.items():
        if role == other:
            peers[_ip(fabric["devices"][name]["loopback"])] = name
    return peers


def session_problems(
    reader: Reader, fabric: dict, nodes: list[str], down=frozenset()
) -> tuple[list[str], dict]:
    """Every expected session established, except those to or from a switch in `down` (a
    drained spine), which must not be. Returns (problems, states read)."""
    problems, states = [], {}
    for node in nodes:
        read = {
            e.keys["peer-address"]: e.value.get("session-state")
            for e in reader.read(node, "bgp_neighbors")
        }
        states[node] = read
        for peer, far in expected_sessions(fabric, node, nodes).items():
            state = read.get(peer, "missing")
            if node in down or far in down:
                if state == "established":
                    problems.append(f"{node} {peer} ({far}) is established but should be down")
            elif state != "established":
                problems.append(f"{node} {peer} ({far}) is {state}, not established")
    return problems, states


def hosting(sot: Sot, segment) -> list[str]:
    """Every leaf that holds the segment's MAC-VRF: its members and any it was detached from."""
    return sorted({m.device for m in segment.members} | set(sot.placement.get(segment.name, [])))


def imet_problems(reader: Reader, name: str, vni: int, leaves: list[str]) -> tuple[list[str], dict]:
    """Each leaf holding the segment sees one IMET destination per other leaf (C3)."""
    problems, counts = [], {}
    want = len(leaves) - 1
    for leaf in leaves:
        found = [e for e in reader.read(leaf, "imet") if e.keys.get("vni") == str(vni)]
        counts[leaf] = len(found)
        if len(found) != want:
            problems.append(
                f"{name}: {leaf} has {len(found)} IMET destinations for VNI {vni}, not {want}"
            )
        for e in found:
            reason = e.value.get("not-programmed-reason") if isinstance(e.value, dict) else None
            if reason:
                problems.append(f"{name}: {leaf} to {e.keys['vtep']} is not programmed: {reason}")
    return problems, counts
