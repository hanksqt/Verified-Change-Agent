"""Operational state of the simulated fabric, derived from the config of every switch.

A model of what Phases 5 and 6 observed on the lab, not of SR Linux internals:

- A BGP session is up when both ends configure it, both groups are enabled (a drain disables them)
  and, for an overlay session, the underlay session between the same two switches is up.
- A leaf gets one IMET destination for each other leaf holding the same VNI whose route target it
  imports, while some spine carries both leaves' overlay sessions.
- MACs appear only after traffic: learnt on the host's own leaf, evpn on the leaves that import it.
- An IP-VRF holds the subnets of its own gateways and of the gateways it imports.
- A ping works when both ends share a working segment, or a working tenant, or the target is the
  gateway of the sender's segment.
"""

import ipaddress
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

BASELINE = Path(__file__).parent / "baseline"
LOCAL = ("srl_nokia-common:local", "net_inst_mgr")
HOST = ("srl_nokia-common:host", "net_inst_mgr")
BGP = ("srl_nokia-common:bgp", "bgp_mgr")
EVPN = ("srl_nokia-common:bgp-evpn", "bgp_evpn_mgr")


def baseline(node: str) -> dict:
    """The config of one switch as recorded on the lab after `vca-lab reset`."""
    return json.loads((BASELINE / f"{node}.json").read_text())


def now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _entry(items: list[dict], key: str, value: str) -> dict:
    return next((i for i in items if str(i.get(key)) == value), {})


def _subif_ips(config: dict, name: str) -> dict[int, str]:
    """Subinterface index to its first IPv4 prefix on one interface."""
    found = {}
    for sub in _entry(config.get("interface", []), "name", name).get("subinterface", []):
        addresses = sub.get("ipv4", {}).get("address", [])
        if addresses and sub.get("admin-state", "enable") == "enable":
            found[int(sub["index"])] = addresses[0]["ip-prefix"]
    return found


def _addresses(config: dict) -> set[str]:
    ips = set()
    for interface in config.get("interface", []):
        for prefix in _subif_ips(config, interface["name"]).values():
            ips.add(str(ipaddress.IPv4Interface(prefix).ip))
    return ips


def _loopback(config: dict) -> str:
    return str(ipaddress.IPv4Interface(_subif_ips(config, "system0")[0]).ip)


def _bgp(config: dict) -> dict:
    default = _entry(config.get("network-instance", []), "name", "default")
    return default.get("protocols", {}).get("bgp", {})


@dataclass(frozen=True)
class Vrf:
    """A MAC-VRF or IP-VRF on one leaf, with what EVPN needs of it."""

    leaf: str
    name: str
    kind: str
    index: int
    vni: int | None
    export_rt: str
    import_rt: str
    interfaces: tuple[str, ...]


def _vrfs(node: str, config: dict) -> list[Vrf]:
    vnis = {}
    for tunnel in config.get("tunnel-interface", []):
        for vx in tunnel.get("vxlan-interface", []):
            vnis[int(vx["index"])] = vx.get("ingress", {}).get("vni")
    found = []
    for ni in config.get("network-instance", []):
        kind = str(ni.get("type", "")).split(":")[-1]
        if kind not in ("mac-vrf", "ip-vrf") or ni.get("admin-state", "enable") != "enable":
            continue
        vx = ni.get("vxlan-interface", [{}])[0].get("name", ".0")
        index = int(vx.rsplit(".", 1)[1])
        vpn = ni.get("protocols", {}).get("bgp-vpn", {}).get("bgp-instance", [{}])[0]
        rt = vpn.get("route-target", {})
        found.append(Vrf(node, ni["name"], kind, index, vnis.get(index), rt.get("export-rt", ""),
                         rt.get("import-rt", ""),
                         tuple(i["name"] for i in ni.get("interface", []))))  # fmt: skip
    return found


@dataclass
class Session:
    up: bool
    last_established: str = ""
    transitions: int = 0


@dataclass
class Host:
    name: str
    leaf: str
    port: str
    ip: str
    vlan: int
    mac: str


@dataclass
class FabricModel:
    fabric: dict
    clock: Callable[[], str] = now
    sessions: dict[tuple[str, str], Session] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)  # hosts that sent or answered traffic

    def __post_init__(self):
        links = [link for link in self.fabric["links"] if link["purpose"] == "host"]
        self.hosts = {}
        for n, link in enumerate(sorted(links, key=lambda x: x["b"]), start=1):
            leaf, port = link["a"].split(":")
            name = link["b"].split(":")[0]
            ip = str(ipaddress.IPv4Interface(link["b_ip"]).ip)
            self.hosts[name] = Host(
                name, leaf, port, ip, int(link["vlan"]), f"1A:00:00:00:00:{n:02X}"
            )

    # Sessions ----------------------------------------------------------------------------------

    def _observe(self, configs: dict[str, dict]) -> dict[tuple[str, str], bool]:
        """Which sessions are up now; remembers each change as the device counts it."""
        owner = {ip: node for node, c in configs.items() for ip in _addresses(c)}
        configured = {}
        for node, config in configs.items():
            bgp = _bgp(config)
            groups = {g["group-name"]: g.get("admin-state", "enable") for g in bgp.get("group", [])}
            for n in bgp.get("neighbor", []):
                configured[(node, n["peer-address"])] = (n["peer-group"], groups)
        up: dict[tuple[str, str], bool] = {}

        def link(node: str, peer: str) -> bool:
            other = owner.get(peer)
            back = [k for k in configured if k[0] == other and owner.get(k[1]) == node]
            group, groups = configured[(node, peer)]
            return (
                bool(back)
                and groups.get(group) == "enable"
                and all(configured[k][1].get(configured[k][0]) == "enable" for k in back)
            )

        underlay = {k: link(*k) for k in configured if configured[k][0] == "underlay"}
        for (node, peer), (group, _) in configured.items():
            if group == "underlay":
                up[(node, peer)] = underlay[(node, peer)]
            else:
                other = owner.get(peer)
                direct = [
                    v for (n, p), v in underlay.items() if n == node and owner.get(p) == other
                ]
                up[(node, peer)] = link(node, peer) and any(direct)
        for key, is_up in up.items():
            known = self.sessions.get(key)
            if known is None:
                self.sessions[key] = Session(is_up, self.clock() if is_up else "", int(is_up))
            elif is_up and not known.up:
                known.up, known.last_established = True, self.clock()
                known.transitions += 1
            else:
                known.up = is_up
        return up

    # Reachability ------------------------------------------------------------------------------

    def _carried(self, configs, up, a: str, b: str) -> bool:
        """Some spine carries the overlay sessions of both leaves."""
        if a == b:
            return True
        spines = {_loopback(configs[n]) for n in configs if n.startswith("spine")}
        return any(up.get((a, s)) and up.get((b, s)) for s in spines)

    def _imports(self, configs, up, a: Vrf, b: Vrf) -> bool:
        """Leaf a's VRF installs what leaf b's VRF exports."""
        same = a.leaf != b.leaf and a.kind == b.kind and a.vni == b.vni
        return same and a.import_rt == b.export_rt and self._carried(configs, up, a.leaf, b.leaf)

    def _attached(self, vrfs: list[Vrf], host: Host) -> Vrf | None:
        member = f"{host.port}.{host.vlan}"
        return next((v for v in vrfs if v.leaf == host.leaf and member in v.interfaces), None)

    def _gateways(self, configs, vrf: Vrf) -> dict[str, str]:
        """Gateway prefix to irb name, for the irbs a MAC-VRF holds."""
        irbs = _subif_ips(configs[vrf.leaf], "irb0")
        return {irbs[int(i.split(".")[1])]: i for i in vrf.interfaces
                if i.startswith("irb0.") and int(i.split(".")[1]) in irbs}  # fmt: skip

    def _tenant(self, vrfs: list[Vrf], vrf: Vrf, irb: str) -> Vrf | None:
        return next((v for v in vrfs if v.leaf == vrf.leaf and v.kind == "ip-vrf"
                     and irb in v.interfaces), None)  # fmt: skip

    def ping(self, configs: dict[str, dict], host: str, ip: str) -> bool:
        up = self._observe(configs)
        vrfs = [v for node, c in configs.items() for v in _vrfs(node, c)]
        source = self.hosts.get(host)
        mine = self._attached(vrfs, source) if source else None
        if mine is None:
            return False
        self.seen.add(host)  # the sender's own leaf learns its MAC either way
        gateways = self._gateways(configs, mine)
        if any(str(ipaddress.IPv4Interface(g).ip) == ip for g in gateways):
            return True
        target = next((h for h in self.hosts.values() if h.ip == ip), None)
        theirs = self._attached(vrfs, target) if target else None
        if theirs is None:
            return False
        if mine.vni == theirs.vni:
            ok = mine == theirs or (self._imports(configs, up, mine, theirs)
                                    and self._imports(configs, up, theirs, mine))  # fmt: skip
        else:
            ok = any(
                a and b and (a == b or (self._imports(configs, up, a, b)
                                        and self._imports(configs, up, b, a)))
                for a in (self._tenant(vrfs, mine, i) for i in gateways.values())
                for b in (self._tenant(vrfs, theirs, i)
                          for i in self._gateways(configs, theirs).values())
            )  # fmt: skip
        if ok:
            self.seen.add(target.name)
        return ok

    # State -------------------------------------------------------------------------------------

    def state(self, configs: dict[str, dict]) -> dict[str, dict]:
        """Per switch, a tree of state leaves to lay over its config with `tree.merge`."""
        up = self._observe(configs)
        vrfs = [v for node, c in configs.items() for v in _vrfs(node, c)]
        return {node: self._switch(configs, up, vrfs, node) for node in configs}

    def _switch(self, configs, up, vrfs: list[Vrf], node: str) -> dict:
        config = configs[node]
        neighbors = []
        for n in _bgp(config).get("neighbor", []):
            s = self.sessions[(node, n["peer-address"])]
            entry = {"peer-address": n["peer-address"],
                     "session-state": "established" if s.up else "active",
                     "last-state": "openconfirm" if s.up else "established",
                     "established-transitions": str(s.transitions)}  # fmt: skip
            if s.last_established:
                entry["last-established"] = s.last_established
            neighbors.append(entry)
        routes, groups = self._default_routes(configs, up, node)
        instances = [{"name": "default", "protocols": {"bgp": {"neighbor": neighbors}},
                      "route-table": {"ipv4-unicast": {"route": routes},
                                      "next-hop-group": groups}}]  # fmt: skip
        tunnels = []
        for vrf in (v for v in vrfs if v.leaf == node):
            entry = {"name": vrf.name, "oper-state": "up"}
            if vrf.kind == "mac-vrf":
                entry["bridge-table"] = {"mac-table": {"mac": self._macs(configs, up, vrfs, vrf)}}
                found = [{"vtep": _loopback(configs[o.leaf]), "vni": vrf.vni,
                          "multicast-forwarding": "BUM"}
                         for o in vrfs if self._imports(configs, up, vrf, o)]  # fmt: skip
                tunnels.append({"index": vrf.index, "bridge-table": {
                    "multicast-destinations": {"destination": found}}})  # fmt: skip
            else:
                entry["route-table"] = {"ipv4-unicast": {"route": self._ipvrf_routes(
                    configs, up, vrfs, vrf)}}  # fmt: skip
            instances.append(entry)
        tree = {
            "interface": [{"name": i["name"], "oper-state": "up"
                           if i.get("admin-state", "enable") == "enable" else "down"}
                          for i in config.get("interface", [])],
            "network-instance": instances,
        }  # fmt: skip
        if tunnels:
            tree["tunnel-interface"] = [{"name": "vxlan1", "vxlan-interface": tunnels}]
        return tree

    def _default_routes(self, configs, up, node: str) -> tuple[list[dict], list[dict]]:
        """Own loopback and uplink subnets, plus the loopbacks BGP brings in over live sessions."""
        owner = {ip: n for n, c in configs.items() for ip in _addresses(c)}
        reach: dict[str, set[str]] = {}  # loopback to next hops
        for (n, peer), is_up in up.items():
            if n != node or not is_up or peer in {_loopback(c) for c in configs.values()}:
                continue
            other = owner[peer]
            reach.setdefault(_loopback(configs[other]), set()).add(peer)
            if other.startswith("spine"):  # a spine passes on every other leaf's loopback
                for (m, p), u in up.items():
                    if m == other and u and owner.get(p, node) != node and p not in {
                        _loopback(c) for c in configs.values()}:  # fmt: skip
                        reach.setdefault(_loopback(configs[owner[p]]), set()).add(peer)
        routes, groups = [], []
        for prefix, kind in [(f"{_loopback(configs[node])}/32", HOST)] + [
            (str(ipaddress.IPv4Interface(p).network), LOCAL)
            for i in configs[node].get("interface", []) if i["name"].startswith("ethernet")
            for p in _subif_ips(configs[node], i["name"]).values()
        ]:  # fmt: skip
            routes.append(_route(prefix, kind, "default", len(routes)))
        for loopback, hops in sorted(reach.items()):
            index = str(1000 + len(groups))
            hops_list = [{"index": k, "ip-address": h} for k, h in enumerate(sorted(hops))]
            groups.append({"index": index, "next-hop": hops_list})
            routes.append(_route(f"{loopback}/32", BGP, "default", 0) | {"next-hop-group": index})
        return routes, groups

    def _macs(self, configs, up, vrfs: list[Vrf], vrf: Vrf) -> list[dict]:
        macs = []
        for name in sorted(self.seen):
            host = self.hosts[name]
            where = self._attached(vrfs, host)
            if where == vrf:
                macs.append({"address": host.mac, "type": "learnt",
                             "destination": f"{host.port}.{host.vlan}"})  # fmt: skip
            elif where and self._imports(configs, up, vrf, where):
                vtep = _loopback(configs[where.leaf])
                tunnel = f"vxlan-interface:vxlan1.{vrf.index} vtep:{vtep} vni:{vrf.vni}"
                macs.append({"address": host.mac, "type": "evpn", "destination": tunnel})
        return macs

    def _ipvrf_routes(self, configs, up, vrfs: list[Vrf], vrf: Vrf) -> list[dict]:
        routes = []
        for other in [vrf] + [o for o in vrfs if self._imports(configs, up, vrf, o)]:
            irbs = _subif_ips(configs[other.leaf], "irb0")
            for name in other.interfaces:
                if name.startswith("irb0.") and int(name.split(".")[1]) in irbs:
                    prefix = str(ipaddress.IPv4Interface(irbs[int(name.split(".")[1])]).network)
                    kind = LOCAL if other == vrf else EVPN
                    routes.append(_route(prefix, kind, vrf.name, len(routes)))
        return routes


def _route(prefix: str, kind: tuple[str, str], instance: str, index: int) -> dict:
    return {"ipv4-prefix": prefix, "route-type": kind[0], "route-owner": kind[1], "id": index,
            "origin-network-instance": instance, "active": True}  # fmt: skip
