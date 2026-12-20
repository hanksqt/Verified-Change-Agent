"""Post-checks inside the rollback window (Section 3.10): C1 to C7, polled for up to 45 s in all.

What each intent type expects is one row of EXPECT; which hosts must (or must not) reach each other
is `pairs`. Nothing else in this module branches on the intent type.
"""

import ipaddress
import itertools
import time
from collections.abc import Callable
from dataclasses import dataclass

from vca import intent
from vca.checks import health, snapshot
from vca.checks.core import CheckResult, Reader, poll, safe
from vca.checks.probe import ProbeError
from vca.device.values import strip_modules
from vca.sot import Sot

BUDGET = 45.0  # Section 3.16


class PostcheckError(ValueError):
    """An intent that has no post-check expectations."""


@dataclass(frozen=True)
class Expect:
    drained: bool = False  # C2: the target spine's sessions are expected down
    c3: str = "skip"  # IMET for the segment: present, absent or skip
    c4: str = "skip"  # host pairs: reach, fail or skip
    c5: bool = False  # remote MACs learnt over EVPN
    c6: str = "skip"  # tenant routes: present, absent or skip


EXPECT = {
    "l2_segment:create": Expect(c3="present", c4="reach", c5=True),
    "l2_segment:delete": Expect(c3="absent", c4="fail"),
    "l3_tenant:create": Expect(c4="reach", c6="present"),
    "l3_tenant:delete": Expect(c4="fail", c6="absent"),
    "port_attach": Expect(c3="present", c4="reach", c5=True),
    "port_detach": Expect(c3="present", c4="fail"),
    "spine_drain": Expect(drained=True, c4="reach"),
    "spine_undrain": Expect(c4="reach"),
}


def kind(wanted) -> str:
    action = getattr(wanted, "action", None)
    return f"{wanted.type}:{action}" if action else wanted.type


def _result(check_id: str, problems: list[str], ok: str, evidence: dict) -> CheckResult:
    evidence = evidence | {"problems": problems}
    if problems:
        return CheckResult(id=check_id, status="fail", summary=problems[0], evidence=evidence)
    return CheckResult(id=check_id, status="pass", summary=ok, evidence=evidence)


def _skip(check_id: str, why: str) -> CheckResult:
    return CheckResult(id=check_id, status="skip", summary=why, evidence={})


# The segment the intent changes, as it is after the change.
def _segment(wanted, sot: Sot):
    if wanted.type == "l2_segment":
        return wanted if wanted.action == "create" else sot.services[wanted.name]
    if wanted.type in ("port_attach", "port_detach"):
        return sot.services[wanted.segment]
    return None


def _leaves(wanted, sot: Sot) -> list[str]:
    """Leaves holding the segment's MAC-VRF once the change is in."""
    seg = _segment(wanted, sot)
    if wanted.type == "l2_segment" and wanted.action == "create":
        return sorted({m.device for m in seg.members})
    extra = {wanted.device} if wanted.type == "port_attach" else set()
    return sorted(set(health.hosting(sot, seg)) | extra)


def _hosts(fabric: dict, ports, vlan: int) -> list[tuple[str, str]]:
    """(host, address) for each host cabled to one of `ports` in this VLAN."""
    wanted = {f"{d}:{p}" for d, p in ports}
    return [
        (link["b"].split(":", 1)[0], str(ipaddress.IPv4Interface(link["b_ip"]).ip))
        for link in fabric["links"]
        if link["purpose"] == "host" and link["a"] in wanted and link.get("vlan") == vlan
    ]


def _ports(seg) -> list[tuple[str, str]]:
    return [(m.device, m.port) for m in seg.members]


def pairs(wanted, sot: Sot) -> list[tuple[str, str]]:
    """(from host, to address) pairs C4 pings."""
    fabric = sot.fabric

    def within(seg):
        hosts = _hosts(fabric, _ports(seg), seg.vlan)
        return [(a[0], b[1]) for a, b in itertools.combinations(hosts, 2)]

    if wanted.type == "l2_segment":
        return within(_segment(wanted, sot))
    if wanted.type in ("port_attach", "port_detach"):
        seg = _segment(wanted, sot)
        port = (wanted.device, wanted.port)
        moved = _hosts(fabric, [port], seg.vlan)
        others = _hosts(fabric, [p for p in _ports(seg) if p != port], seg.vlan)
        return [(m[0], o[1]) for m in moved for o in others]
    if wanted.type == "l3_tenant":
        segs = [sot.services[n] for n in wanted.segments if n in sot.services]
        found = []
        for s1, s2 in itertools.combinations(segs, 2):
            h1, h2 = _hosts(fabric, _ports(s1), s1.vlan), _hosts(fabric, _ports(s2), s2.vlan)
            found += [(a[0], b[1]) for a in h1 for b in h2]
        return found
    # A drain must not break any service that exists.
    return [p for s in sot.services.values() if s.type == "l2_segment" for p in within(s)]


def _value(updates: list) -> object:
    return strip_modules(updates[0][1]) if updates else None


def _bare(value: object) -> object:
    if isinstance(value, str) and value.startswith("srl_nokia-") and ":" in value:
        return value.split(":", 1)[1]  # identityref; never touches target:65000:10100
    return value


def _differs(actual: object, wanted: object, where: str = "") -> str | None:
    """How `actual` falls short of containing `wanted`, or None when it contains it."""
    if isinstance(wanted, dict):
        if not isinstance(actual, dict):
            return f"{where or 'value'} is {actual!r}, not an object"
        for key, value in wanted.items():
            here = f"{where}/{key}" if where else key
            if key not in actual:
                return f"{here} is missing"
            found = _differs(actual[key], value, here)
            if found:
                return found
        return None
    if isinstance(wanted, list):
        if not isinstance(actual, list):
            return f"{where} is {actual!r}, not a list"
        for item in wanted:
            if all(_differs(a, item) for a in actual):
                return f"{where} has no entry like {item!r}"[:200]
        return None
    if isinstance(wanted, bool) or isinstance(actual, bool):
        same = actual == wanted
    else:
        same = actual == wanted or str(_bare(actual)) == str(wanted)
    return None if same else f"{where} is {_bare(actual)!r}, not {wanted!r}"


def op_differences(changeset, reader: Reader) -> list[str]:
    """Each op of the ChangeSet the running config does not yet reflect, as "device op path: why".
    Empty once every op is in (C1); before the apply it is the diff (decision 30)."""
    found = []
    for device in changeset.devices():
        ops = [o for o in changeset.ops if o.device == device]
        running = reader.config(device, [o.path for o in ops])
        for op in ops:
            updates, where = running.get(op.path, []), f"{device} {op.op} {op.path}"
            if op.op == "delete":
                if updates:
                    found.append(f"{where}: still in the running config")
            elif not updates:
                found.append(f"{where}: not in the running config")
            else:
                differs = _differs(_value(updates), op.value)
                if differs:
                    found.append(f"{where}: {differs}")
    return found


def check_c1(
    changeset, reader: Reader, differences: Callable[[], list[str]] | None = None
) -> CheckResult:
    """The decision 30 in-code diff: every op of the ChangeSet is what the device runs. The verifier
    passes `differences` from fabric-ro `diff_changeset`, which runs the same diff as vca-ro."""

    def run() -> CheckResult:
        problems = differences() if differences else op_differences(changeset, reader)
        ok = f"{len(changeset.ops)} ops match the running config"
        return _result("C1", problems, ok, {"devices": changeset.devices()})

    return safe("C1", run)


def check_c2(reader: Reader, sot: Sot, nodes: list[str], drained: set[str]) -> CheckResult:
    def run() -> CheckResult:
        problems, states = health.session_problems(reader, sot.fabric, nodes, drained)
        return _result("C2", problems, "every expected session is as it should be",
                       {"sessions": states, "drained": sorted(drained)})  # fmt: skip

    return safe("C2", run)


def check_c3(wanted, sot: Sot, reader: Reader, expect: str) -> CheckResult:
    seg = _segment(wanted, sot)
    leaves = _leaves(wanted, sot)

    def run() -> CheckResult:
        if expect == "present":
            problems, counts = health.imet_problems(reader, seg.name, seg.vni, leaves)
        else:
            counts = {
                leaf: sum(e.keys.get("vni") == str(seg.vni) for e in reader.read(leaf, "imet"))
                for leaf in leaves
            }
            problems = [
                f"{seg.name}: {leaf} still has {n} IMET destinations for VNI {seg.vni}"
                for leaf, n in counts.items()
                if n
            ]
        return _result("C3", problems, f"IMET for VNI {seg.vni} is {expect}", {"imet": counts})

    return safe("C3", run)


def check_c4(wanted, sot: Sot, prober, expect: str) -> CheckResult:
    found = pairs(wanted, sot)
    if not found:
        return _skip("C4", "no pair of hosts to ping")

    def run() -> CheckResult:
        problems, results = [], []
        for host, target in found:
            got = prober.ping(host, target)
            entry = {"from": host, "to": target, "sent": got.sent, "received": got.received}
            if expect == "reach":
                if got.received < 2:
                    problems.append(f"{host} to {target}: {got.received} of {got.sent} replies")
                else:
                    entry["large"] = prober.ping_large(host, target).received
                    if not entry["large"]:
                        problems.append(f"{host} to {target}: no reply to 1472 bytes, DF set")
            elif got.received:
                problems.append(f"{host} to {target} still answers: {got.received} of {got.sent}")
            results.append(entry)
        ok = f"{len(found)} host pairs {'reach' if expect == 'reach' else 'no longer reach'}"
        return _result("C4", problems, ok, {"pings": results})

    def guarded() -> CheckResult:
        try:
            return run()
        except ProbeError as e:
            return CheckResult(id="C4", status="fail", summary=f"C4 probe refused: {e}",
                               evidence={"error": str(e)})  # fmt: skip

    return safe("C4", guarded)


def check_c5(wanted, sot: Sot, reader: Reader) -> CheckResult:
    seg = _segment(wanted, sot)
    ports = _ports(seg) + ([(wanted.device, wanted.port)] if wanted.type == "port_attach" else [])

    def run() -> CheckResult:
        problems, seen = [], {}
        for leaf in sorted({d for d, _ in ports}):
            remote = _hosts(sot.fabric, [p for p in ports if p[0] != leaf], seg.vlan)
            evpn = sum(
                e.keys["name"] == intent.mac_vrf(seg.name) and e.value.get("type") == "evpn"
                for e in reader.read(leaf, "mac_table")
            )
            seen[leaf] = {"evpn": evpn, "want": len(remote)}
            if evpn < len(remote):
                problems.append(f"{leaf} {intent.mac_vrf(seg.name)} has {evpn} EVPN MACs, "
                                f"not {len(remote)}")  # fmt: skip
        return _result("C5", problems, "remote host MACs learnt over EVPN", {"evpn_macs": seen})

    return safe("C5", run)


def check_c6(wanted, sot: Sot, reader: Reader, expect: str) -> CheckResult:
    vrf = intent.ip_vrf(wanted.name)
    segs = [sot.services[n] for n in wanted.segments if n in sot.services]
    leaves = sorted({leaf for s in segs for leaf in health.hosting(sot, s)})
    subnets = sorted(str(ipaddress.IPv4Interface(g).network) for g in wanted.gateways.values())

    def run() -> CheckResult:
        problems, seen = [], {}
        for leaf in leaves:
            prefixes = {e.keys["ipv4-prefix"] for e in reader.read(leaf, "ipvrf_routes")
                        if e.keys["name"] == vrf}  # fmt: skip
            seen[leaf] = sorted(prefixes)
            if expect == "present":
                problems += [
                    f"{leaf} {vrf} has no route to {s}" for s in subnets if s not in prefixes
                ]
            elif prefixes:
                problems.append(f"{leaf} {vrf} still has {len(prefixes)} routes")
        return _result("C6", problems, f"{vrf} routes are {expect}", {"routes": seen})

    return safe("C6", run)


def _touched_instances(wanted, node: str) -> set[str]:
    if wanted.type == "l2_segment":
        return {intent.mac_vrf(wanted.name)}
    if wanted.type == "l3_tenant":
        return {intent.ip_vrf(wanted.name)} | {intent.mac_vrf(s) for s in wanted.segments}
    if wanted.type in ("port_attach", "port_detach"):
        return {intent.mac_vrf(wanted.segment)}
    return {"default"} if node == wanted.spine else set()


def check_c7(wanted, sot, reader, baseline: dict, change_id: str, nodes: list[str]) -> CheckResult:
    """Nothing else changed: no other commit, no session reset, no other instance edited,
    every other segment's IMET count as before."""
    spine = getattr(wanted, "spine", None)
    own = _segment(wanted, sot)

    def run() -> CheckResult:
        now = snapshot.take(reader, sot.fabric, nodes)
        problems = []
        for node in nodes:
            before, after = baseline["devices"].get(node), now["devices"][node]
            if before is None:
                problems.append(f"{node} is not in the baseline snapshot")
                continue
            for e in reader.read(node, "commits"):
                if (
                    int(e.keys["id"]) > before["last_commit"]
                    and e.value.get("persist-id") != change_id
                ):
                    who = e.value.get("username", "someone")
                    problems.append(f"{node}: commit {e.keys['id']} by {who} is not this change")
            peers = health.expected_sessions(sot.fabric, node, nodes)
            for peer, was in before["sessions"].items():
                if spine is not None and spine in (node, peers.get(peer)):
                    continue  # the drain or undrain touched it
                still = after["sessions"].get(peer, {})
                if (still.get("last_established"), still.get("transitions")) != (
                    was["last_established"], was["transitions"],
                ):  # fmt: skip
                    problems.append(f"{node} session {peer} was re-established")
            for name in sorted(set(before["config"]) | set(after["config"])):
                if name in _touched_instances(wanted, node):
                    continue
                if before["config"].get(name) != after["config"].get(name):
                    problems.append(f"{node} network-instance {name} changed")
        for name, seg in sorted(sot.services.items()):
            if seg.type != "l2_segment" or (own is not None and seg.name == own.name):
                continue
            for leaf in health.hosting(sot, seg):
                if leaf in nodes and leaf in baseline["devices"]:
                    was = baseline["devices"][leaf].get("imet", {}).get(str(seg.vni))
                    is_ = now["devices"][leaf].get("imet", {}).get(str(seg.vni))
                    if was != is_:
                        problems.append(f"{name}: {leaf} IMET count went from {was} to {is_}")
        return _result("C7", problems, "nothing outside the change moved", {"snapshot": now["id"]})

    return safe("C7", run)


def run_post(
    wanted,
    changeset,
    sot: Sot,
    reader: Reader,
    prober,
    baseline: dict,
    change_id: str,
    nodes: list[str],
    budget: float = BUDGET,
    clock=time.monotonic,
    sleep=time.sleep,
    differences: Callable[[], list[str]] | None = None,
) -> list[CheckResult]:
    if kind(wanted) not in EXPECT:
        raise PostcheckError(f"no post-check expectations for {kind(wanted)}")
    expect = EXPECT[kind(wanted)]
    deadline = clock() + budget

    def polled(check) -> CheckResult:
        return poll(check, budget=max(0.0, deadline - clock()), clock=clock, sleep=sleep)

    drained = set(sot.drained)  # spines drained before this change stay down
    if wanted.type in ("spine_drain", "spine_undrain"):
        drained = drained | {wanted.spine} if expect.drained else drained - {wanted.spine}
    results = [
        polled(lambda: check_c1(changeset, reader, differences)),
        polled(lambda: check_c2(reader, sot, nodes, drained)),
        polled(lambda: check_c3(wanted, sot, reader, expect.c3)) if expect.c3 != "skip"
        else _skip("C3", "no L2 VNI in this intent"),
        polled(lambda: check_c4(wanted, sot, prober, expect.c4)),  # before C5: MACs need traffic
        polled(lambda: check_c5(wanted, sot, reader)) if expect.c5
        else _skip("C5", "no new MACs expected"),
        polled(lambda: check_c6(wanted, sot, reader, expect.c6)) if expect.c6 != "skip"
        else _skip("C6", "not a tenant intent"),
        polled(lambda: check_c7(wanted, sot, reader, baseline, change_id, nodes)),
    ]  # fmt: skip
    return results
