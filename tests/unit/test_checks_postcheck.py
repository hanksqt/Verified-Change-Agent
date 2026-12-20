import dataclasses
from pathlib import Path

import pytest
import yaml

from vca import intent, sot
from vca.checks import postcheck, snapshot
from vca.checks.probe import PingResult, ProbeError
from vca.device.values import Entry
from vca.render import services

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
BASE = sot.load(REPO)
NODES = ["spine1", "leaf1", "leaf2", "leaf3"]  # recorded with web, app and tenant-a applied
CHANGE = "01a29095-8caf-72c0-8f67-0447bb1fac41"
H = {"h1": "10.100.0.11", "h2": "10.100.0.12", "h3": "10.200.0.13", "h4": "10.200.0.14"}


def load(name, **changes):
    return intent.parse_intent(yaml.safe_load((INTENTS / f"{name}.yaml").read_text()) | changes)


def with_services(*names):
    parsed = {load(f"{n}-create").name: load(f"{n}-create") for n in names}
    placement = {
        n: sorted({m.device for m in s.members})
        for n, s in parsed.items()
        if s.type == "l2_segment"
    }
    return dataclasses.replace(BASE, services=parsed, placement=placement)


class Prober:
    """Answers every ping with `received` replies and records who pinged whom."""

    def __init__(self, received=3, fail=None):
        self.received, self.fail, self.calls = received, fail, []

    def ping(self, host, target):
        if self.fail:
            raise self.fail
        self.calls.append((host, target))
        return PingResult(host, target, 3, self.received)

    def ping_large(self, host, target):
        return PingResult(host, target, 1, min(self.received, 1))


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def run(wanted, current, reader, prober=None, baseline=None, nodes=NODES, changeset=None):
    cs = changeset or services.render(wanted, current)
    base = baseline or snapshot.take(reader, BASE.fabric, nodes)
    clock = Clock()
    results = postcheck.run_post(wanted, cs, current, reader, prober or Prober(), base, CHANGE,
                                 nodes, clock=clock.now, sleep=clock.sleep)  # fmt: skip
    return {r.id: r for r in results}


def statuses(results):
    return {k: r.status for k, r in results.items()}


def test_every_intent_type_has_one_row_of_expectations():
    assert set(postcheck.EXPECT) == {
        "l2_segment:create", "l2_segment:delete", "l3_tenant:create", "l3_tenant:delete",
        "port_attach", "port_detach", "spine_drain", "spine_undrain",
    }  # fmt: skip


def test_web_create_passes_c1_to_c5_and_c7_on_the_recorded_fabric(recorded):
    prober = Prober()
    results = run(load("web-create"), BASE, recorded("services"), prober)
    assert statuses(results) == {
        "C1": "pass", "C2": "pass", "C3": "pass", "C4": "pass", "C5": "pass", "C6": "skip",
        "C7": "pass",
    }  # fmt: skip
    assert prober.calls == [("h1", H["h2"])]
    assert results["C3"].evidence["imet"] == {"leaf1": 1, "leaf2": 1}
    assert results["C5"].evidence["evpn_macs"] == {"leaf1": {"evpn": 1, "want": 1},
                                                   "leaf2": {"evpn": 1, "want": 1}}  # fmt: skip


def test_c3_fails_with_the_count_when_a_member_imports_no_imet_route(recorded):
    entries = recorded("services").read("leaf1", "imet")
    reader = recorded(
        "services", answers={("leaf1", "imet"): [e for e in entries if e.keys["vni"] != "10100"]}
    )
    c3 = run(load("web-create"), BASE, reader)["C3"]
    assert c3.status == "fail" and c3.evidence["imet"] == {"leaf1": 0, "leaf2": 1}
    assert c3.summary == "web: leaf1 has 0 IMET destinations for VNI 10100, not 1"


def test_c4_fails_when_the_hosts_cannot_reach_each_other(recorded):
    c4 = run(load("web-create"), BASE, recorded("services"), Prober(received=1))["C4"]
    assert c4.status == "fail" and c4.summary == "h1 to 10.100.0.12: 1 of 3 replies"


def test_c4_fails_with_the_error_when_a_probe_is_refused(recorded):
    prober = Prober(fail=ProbeError("10.9.9.9 is not in the probe allow-list"))
    c4 = run(load("web-create"), BASE, recorded("services"), prober)["C4"]
    assert c4.status == "fail" and "allow-list" in c4.evidence["error"]


def test_a_delete_expects_no_imet_no_config_and_no_reply(recorded):
    gone = {(leaf, "imet"): [] for leaf in ("leaf1", "leaf2")}
    reader = recorded("services", answers=gone, config_folder="gnmi")  # no config recorded
    current = with_services("web")
    wanted = load("web-delete")
    results = run(wanted, current, reader, Prober(received=0))
    assert {k: results[k].status for k in ("C1", "C3", "C4")} == {
        "C1": "pass", "C3": "pass", "C4": "pass",
    }  # fmt: skip
    still = run(wanted, current, reader, Prober(received=3))["C4"]
    assert still.status == "fail" and still.summary == "h1 to 10.100.0.12 still answers: 3 of 3"


def test_detach_expects_the_detached_host_to_lose_its_peer(recorded):
    prober = Prober(received=0)
    c4 = run(load("app-detach-leaf1"), with_services("app"), recorded("services"), prober)["C4"]
    assert c4.status == "pass" and prober.calls == [("h4", H["h3"])]


def test_c1_names_the_path_whose_running_config_differs(recorded):
    sub = "/interface[name=ethernet-1/1]/subinterface[index=100]"
    wrong = [[sub, {"admin-state": "disable", "type": "srl_nokia-interfaces:bridged"}]]
    reader = recorded("services", configs={("leaf2", sub): wrong, ("leaf1", sub): []})
    c1 = run(load("web-create"), BASE, reader)["C1"]
    assert c1.status == "fail"
    assert c1.evidence["problems"] == [
        f"leaf1 update {sub}: not in the running config",
        f"leaf2 update {sub}: admin-state is 'disable', not 'enable'",
    ]


def test_a_tenant_passes_c6_with_both_subnets_on_every_leaf(recorded):
    prober = Prober()
    results = run(
        load("tenant-a-create"), with_services("web", "app"), recorded("services"), prober
    )
    assert results["C6"].status == "pass"
    assert sorted(prober.calls) == [
        ("h1", H["h3"]), ("h1", H["h4"]), ("h2", H["h3"]), ("h2", H["h4"]),
    ]  # fmt: skip


def test_c6_fails_when_a_leaf_lacks_a_remote_subnet(recorded):
    routes = recorded("services").read("leaf3", "ipvrf_routes")
    kept = [e for e in routes if e.keys["ipv4-prefix"] != "10.100.0.0/24"]
    reader = recorded("services", answers={("leaf3", "ipvrf_routes"): kept})
    c6 = run(load("tenant-a-create"), with_services("web", "app"), reader)["C6"]
    assert (
        c6.status == "fail" and c6.summary == "leaf3 ipvrf-tenant-a has no route to 10.100.0.0/24"
    )


def test_a_drain_expects_the_spine_sessions_down(recorded):
    reader = recorded("drained")
    drain = load("spine1-drain")
    cs = services.render(drain, BASE)
    assert run(drain, BASE, reader, nodes=["spine1", "leaf1"], changeset=cs)["C2"].status == "pass"
    web = run(load("web-create"), BASE, reader, nodes=["spine1", "leaf1"])["C2"]
    assert web.status == "fail"
    assert "leaf1 10.0.1.1 (spine1) is opensent, not established" in web.evidence["problems"]


def test_while_a_spine_is_drained_every_change_expects_its_sessions_down(recorded):
    while_drained = dataclasses.replace(BASE, drained=frozenset({"spine1"}))
    web = run(load("web-create"), while_drained, recorded("drained"), nodes=["spine1", "leaf1"])
    assert web["C2"].status == "pass"
    undrain = load("spine1-undrain")
    up = run(undrain, while_drained, recorded("services"), nodes=["spine1", "leaf1"],
             changeset=services.render(undrain, while_drained))  # fmt: skip
    assert up["C2"].status == "pass"


def _with_commit(reader, node, **fields):
    entries = reader.read(node, "commits")
    return entries + [Entry({"id": "36"}, {"username": "admin", "status": "complete"} | fields)]


def test_c7_fails_and_names_the_switch_of_a_commit_that_is_not_this_change(recorded):
    base = recorded("services")
    reader = recorded("services", answers={("leaf3", "commits"): _with_commit(base, "leaf3")})
    baseline = snapshot.take(base, BASE.fabric, NODES)
    c7 = run(load("web-create"), BASE, reader, baseline=baseline)["C7"]
    assert c7.status == "fail" and c7.summary == "leaf3: commit 36 by admin is not this change"
    ours = _with_commit(base, "leaf3", **{"persist-id": CHANGE, "username": "vca-rw"})
    reader = recorded("services", answers={("leaf3", "commits"): ours})
    assert run(load("web-create"), BASE, reader, baseline=baseline)["C7"].status == "pass"


def test_c7_catches_a_session_that_flapped_even_though_it_is_established_again(recorded):
    base = recorded("services")
    peers = base.read("leaf3", "bgp_neighbors")
    first = peers[0]
    flapped = Entry(first.keys, first.value | {"last-established": "2026-12-19T23:59:59.000Z"})
    reader = recorded("services", answers={("leaf3", "bgp_neighbors"): [flapped, *peers[1:]]})
    baseline = snapshot.take(base, BASE.fabric, NODES)
    c7 = run(load("web-create"), BASE, reader, baseline=baseline)["C7"]
    assert c7.status == "fail"
    assert c7.summary == f"leaf3 session {first.keys['peer-address']} was re-established"


def test_c7_ignores_the_instance_the_change_owns_but_not_another_one(recorded):
    base = recorded("services")
    baseline = snapshot.take(base, BASE.fabric, NODES)

    def edited(node, name):
        found = base.read(node, "ni_config")
        return [Entry(e.keys, e.value | {"description": "x"}) if e.keys["name"] == name else e
                for e in found]  # fmt: skip

    own = recorded("services", answers={("leaf2", "ni_config"): edited("leaf2", "mac-web")})
    assert run(load("web-create"), BASE, own, baseline=baseline)["C7"].status == "pass"
    other = recorded("services", answers={("leaf2", "ni_config"): edited("leaf2", "default")})
    c7 = run(load("web-create"), BASE, other, baseline=baseline)["C7"]
    assert c7.status == "fail" and c7.summary == "leaf2 network-instance default changed"


def test_an_unreachable_switch_fails_the_checks_that_read_it(recorded):
    reader = recorded("services", down={"leaf2"})
    baseline = snapshot.take(recorded("services"), BASE.fabric, NODES)
    results = run(load("web-create"), BASE, reader, baseline=baseline)
    assert {k: results[k].status for k in ("C1", "C2", "C3", "C7")} == dict.fromkeys(
        ("C1", "C2", "C3", "C7"), "fail"
    )
    assert "connection refused" in results["C3"].evidence["error"]


@pytest.mark.parametrize("bad", ["l3_out"])
def test_an_intent_without_expectations_is_refused(recorded, bad):
    wanted = intent.parse_intent({"type": "l3_out", "tenant": "tenant-a", "device": "leaf3",
                                  "port": "ethernet-1/10", "local_ip": "172.16.10.1/30",
                                  "peer_ip": "172.16.10.2", "peer_as": 65500})  # fmt: skip
    with pytest.raises(postcheck.PostcheckError, match=bad):
        postcheck.run_post(wanted, None, BASE, recorded("services"), Prober(), {}, CHANGE, NODES)


def test_c1_fails_a_delete_whose_path_is_still_running(recorded):
    # The recorded config still holds web: the delete has not happened.
    c1 = run(load("web-delete"), with_services("web"), recorded("services"), Prober(0))["C1"]
    assert c1.status == "fail"
    assert (
        "leaf1 delete /network-instance[name=mac-web]: still in the running config"
        in (c1.evidence["problems"])
    )


def test_c7_catches_a_flap_on_a_session_to_a_switch_outside_the_checked_ones(recorded):
    # leaf1 peers with spine2 (10.0.1.2), which is not in NODES.
    base = recorded("services")
    peers = base.read("leaf1", "bgp_neighbors")
    flapped = [Entry(e.keys, e.value | {"last-established": "2026-12-19T23:59:59.000Z"})
               if e.keys["peer-address"] == "10.0.1.2" else e for e in peers]  # fmt: skip
    reader = recorded("services", answers={("leaf1", "bgp_neighbors"): flapped})
    baseline = snapshot.take(base, BASE.fabric, NODES)
    c7 = run(load("web-create"), BASE, reader, baseline=baseline)["C7"]
    assert c7.status == "fail" and c7.summary == "leaf1 session 10.0.1.2 was re-established"


def test_c7_fails_when_the_baseline_lacks_a_switch_it_checks(recorded):
    reader = recorded("services")
    baseline = snapshot.take(reader, BASE.fabric, NODES)
    del baseline["devices"]["leaf2"]
    c7 = run(load("app-create"), with_services("web"), reader, baseline=baseline)["C7"]
    assert (
        c7.status == "fail" and "leaf2 is not in the baseline snapshot" in c7.evidence["problems"]
    )


class NoConfig:
    """A reader whose config reads must never happen: C1 gets its differences elsewhere."""

    def __init__(self, inner):
        self.inner = inner

    def read(self, node, name):
        return self.inner.read(node, name)

    def config(self, node, paths):
        raise AssertionError("C1 read the running config itself")


def test_c1_takes_its_differences_from_the_caller_when_given(recorded):
    wanted, clock = load("web-create"), Clock()
    reader = NoConfig(recorded("services"))
    lines = ["leaf2 update /interface[name=ethernet-1/1]: not in the running config"]
    results = postcheck.run_post(
        wanted, services.render(wanted, BASE), BASE, reader, Prober(),
        snapshot.take(reader, BASE.fabric, NODES), CHANGE, NODES, clock=clock.now,
        sleep=clock.sleep, differences=lambda: lines,
    )  # fmt: skip
    c1 = results[0]
    assert (c1.id, c1.status, c1.evidence["problems"]) == ("C1", "fail", lines)
    assert all(r.status == "pass" for r in results[1:] if r.id != "C6")
