"""The Containerlab files and the README tables must say what sot/fabric.yaml says (Section 3.4)."""

import ipaddress
from pathlib import Path

import pytest
import yaml

from vca import sot

REPO = Path(__file__).resolve().parents[2]
FABRIC = sot.load(REPO).fabric
TOPOLOGIES = {"full": REPO / "lab/vca.clab.yml", "mini": REPO / "lab/vca-mini.clab.yml"}


def clab_endpoint(endpoint):
    device, ifname = endpoint.split(":")
    return f"{device}:{ifname.replace('ethernet-', 'e').replace('/', '-')}"


def expected_exec(device):
    seg_name = FABRIC["devices"][device]["segment"]
    seg = FABRIC["segments"][seg_name]
    link = next(link for link in FABRIC["links"] if link["b"] == f"{device}:eth1")
    vif = f"eth1.{seg['vlan']}"
    cmds = [
        f"ip link add link eth1 name {vif} type vlan id {seg['vlan']}",
        f"ip addr add {link['b_ip']} dev {vif}",
        f"ip link set {vif} up",
    ]
    for other_name, other in FABRIC["segments"].items():
        if other_name != seg_name:
            cmds.append(f"ip route add {other['subnet']} via {seg['gateway']}")
    return cmds


@pytest.mark.parametrize("profile", ["full", "mini"])
def test_topology_matches_the_source_of_truth(profile):
    topo = yaml.safe_load(TOPOLOGIES[profile].read_text())
    members = FABRIC["profiles"][profile]

    assert topo["name"] == FABRIC["lab"]
    assert topo["mgmt"] == {
        "network": FABRIC["mgmt"]["network"],
        "ipv4-subnet": FABRIC["mgmt"]["subnet"],
    }
    nodes = topo["topology"]["nodes"]
    assert list(nodes) == members
    for name in members:
        dev, node = FABRIC["devices"][name], nodes[name]
        assert (node["kind"], node["image"], node["mgmt-ipv4"]) == (
            dev["kind"],
            dev["image"],
            dev["mgmt"],
        ), name
        if dev["kind"] == "nokia_srlinux":
            assert node["startup-config"] == f"../run/startup/{name}.cli", name
        elif dev["kind"] == "frr":
            assert node["startup-config"] == f"../run/startup/{name}.conf", name
            assert node["daemons"] == ["bgpd"], name
        else:
            assert node["exec"] == expected_exec(name), name

    want = [
        sorted([clab_endpoint(link["a"]), clab_endpoint(link["b"])])
        for link in FABRIC["links"]
        if {link["a"].split(":")[0], link["b"].split(":")[0]} <= set(members)
    ]
    got = [sorted(link["endpoints"]) for link in topo["topology"]["links"]]
    assert got == want


@pytest.mark.parametrize(
    "link",
    [link for link in FABRIC["links"] if link["purpose"] == "underlay"],
    ids=lambda x: x["id"],
)
def test_every_underlay_30_has_the_leaf_on_1_and_the_spine_on_2(link):
    spine = ipaddress.IPv4Interface(link["a_ip"])
    leaf = ipaddress.IPv4Interface(link["b_ip"])
    assert spine.network.prefixlen == 30 and spine.network == leaf.network
    assert int(leaf.ip) - int(leaf.network.network_address) == 1
    assert int(spine.ip) - int(spine.network.network_address) == 2


def nodes_table():
    rows = [
        "| Node | Container | Kind | Image | Role | ASN | Loopback | mgmt IPv4 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for name, d in FABRIC["devices"].items():
        rows.append(
            f"| {name} | clab-{FABRIC['lab']}-{name} | `{d['kind']}` | `{d['image']}` | {d['role']}"
            f" | {d.get('asn', 'none')} | {d.get('loopback', 'none')} | {d['mgmt']} |"
        )
    return "\n".join(rows)


def links_table():
    rows = [
        "| Link | Endpoint A | A address | Endpoint B | B address | Subnet | VLAN | Purpose |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for link in FABRIC["links"]:
        subnet = ipaddress.IPv4Interface(link["b_ip"]).network
        rows.append(
            f"| {link['id']} | {link['a']} | {link.get('a_ip', 'trunk')} | {link['b']}"
            f" | {link['b_ip']} | {subnet} | {link.get('vlan', 'none')} | {link['purpose']} |"
        )
    return "\n".join(rows)


@pytest.mark.parametrize("table", [nodes_table, links_table], ids=["nodes", "links"])
def test_readme_tables_match_the_source_of_truth(table):
    assert table() in (REPO / "README.md").read_text()
