"""Renderer goldens. The create goldens hold the payloads that validated and pinged on the lab."""

import dataclasses
import json
from pathlib import Path

import pytest
import yaml

from vca import changeset, sot
from vca.intent import parse_intent
from vca.render import services
from vca.render.services import RenderError

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
GOLDEN = REPO / "tests" / "fixtures" / "render"
SOT = sot.load(REPO)


def load(name):
    return parse_intent(yaml.safe_load((INTENTS / f"{name}.yaml").read_text()))


def with_services(*names, placement=None, **overrides):
    found = {load(f"{n}-create").name: load(f"{n}-create") for n in names}
    found |= overrides
    placed = {
        name: sorted({m.device for m in svc.members})
        for name, svc in found.items()
        if svc.type == "l2_segment"
    }
    return dataclasses.replace(SOT, services=found, placement=placed | (placement or {}))


def segment(name, members):
    data = load(f"{name}-create").model_dump(mode="json")
    return parse_intent(data | {"members": members})


# After S08: leaf1 ethernet-1/2 left app, but leaf1 still holds mac-app.
APP_DETACHED = segment("app", [{"device": "leaf3", "port": "ethernet-1/1"}])
AFTER_DETACH = with_services(app=APP_DETACHED, placement={"app": ["leaf1", "leaf3"]})

CASES = {
    "web-create": with_services(),
    "app-create": with_services(),
    "tenant-a-create": with_services("web", "app"),
    "web-delete": with_services("web"),
    "tenant-a-delete": with_services("web", "app", "tenant-a"),
    "app-attach-leaf1": AFTER_DETACH,
    "app-detach-leaf1": with_services("app"),
    "spine1-drain": with_services(),
    "spine1-undrain": with_services(),
}


@pytest.mark.parametrize("name", CASES)
def test_each_intent_renders_its_golden(name):
    rendered = services.render(load(name), CASES[name])
    assert rendered.as_dicts() == json.loads((GOLDEN / f"{name}.json").read_text())


@pytest.mark.parametrize("name", CASES)
def test_rendering_is_byte_stable(name):
    first = services.render(load(name), CASES[name])
    again = services.render(load(name), CASES[name])
    assert changeset.canonical(first.as_dicts()) == changeset.canonical(again.as_dicts())


@pytest.mark.parametrize(
    ("intent", "context", "message"),
    [
        ("web-delete", with_services("web", "app", "tenant-a"), "tenant-a still uses web"),
        ("web-delete", with_services(), "no service named web"),
        ("tenant-a-create", with_services("web"), "no segment named app"),
        ("tenant-a-create", with_services("web", "app", "tenant-a"), "already exists"),
        ("web-create", with_services("web"), "already exists"),
        ("app-attach-leaf1", with_services("app"), "already a member"),
        ("app-detach-leaf1", AFTER_DETACH, "not a member"),
        (
            "app-detach-leaf1",
            with_services(app=segment("app", [{"device": "leaf1", "port": "ethernet-1/2"}])),
            "last port",
        ),
    ],
)
def test_a_render_that_would_break_the_fabric_is_refused(intent, context, message):
    with pytest.raises(RenderError, match=message):
        services.render(load(intent), context)


def test_attaching_a_port_on_a_leaf_without_the_segment_builds_it_there():
    attach = parse_intent(
        {"type": "port_attach", "segment": "app", "device": "leaf2", "port": "ethernet-1/1"}
    )
    cs = services.render(attach, with_services("app"))
    assert [(o.device, o.path) for o in cs.ops] == [
        ("leaf2", "/interface[name=ethernet-1/1]/subinterface[index=200]"),
        ("leaf2", "/network-instance[name=mac-app]"),
        ("leaf2", "/tunnel-interface[name=vxlan1]/vxlan-interface[index=200]"),
    ]


def test_deletes_reach_every_leaf_that_still_holds_the_segment():
    gone = parse_intent(load("app-create").model_dump(mode="json") | {"action": "delete"})
    cs = services.render(gone, AFTER_DETACH)
    assert {(o.device, o.path) for o in cs.ops} == {
        ("leaf1", "/tunnel-interface[name=vxlan1]/vxlan-interface[index=200]"),
        ("leaf1", "/network-instance[name=mac-app]"),
        ("leaf3", "/interface[name=ethernet-1/1]/subinterface[index=200]"),
        ("leaf3", "/tunnel-interface[name=vxlan1]/vxlan-interface[index=200]"),
        ("leaf3", "/network-instance[name=mac-app]"),
    }
    tenant = with_services(
        "web", "tenant-a", app=APP_DETACHED, placement={"app": ["leaf1", "leaf3"]}
    )
    cs = services.render(load("tenant-a-delete"), tenant)
    assert ("leaf1", "/interface[name=irb0]/subinterface[index=200]") in {
        (o.device, o.path) for o in cs.ops
    }


def test_only_spines_drain_and_only_leaves_take_services():
    with pytest.raises(RenderError, match="leaf1 is not a spine"):
        services.render(parse_intent({"type": "spine_drain", "spine": "leaf1"}), SOT)
    web_on_spine = load("web-create").model_dump(mode="json")
    web_on_spine["members"] = [{"device": "spine1", "port": "ethernet-1/1"}]
    with pytest.raises(RenderError, match="spine1 is not a leaf"):
        services.render(parse_intent(web_on_spine), SOT)


def test_a_delete_must_name_the_vlan_the_service_has():
    stale = parse_intent(load("web-delete").model_dump(mode="json") | {"vlan": 101})
    with pytest.raises(RenderError, match="vlan 101 but web has 100"):
        services.render(stale, with_services("web"))


def test_l3_out_is_not_built():
    wan = {"type": "l3_out", "tenant": "tenant-a", "device": "leaf3", "port": "ethernet-1/10",
           "local_ip": "172.16.10.1/30", "peer_ip": "172.16.10.2", "peer_as": 65500}  # fmt: skip
    with pytest.raises(RenderError, match="stretch"):
        services.render(parse_intent(wan), SOT)


def _rts(cs, device):
    for op in cs.ops:
        if op.device == device and op.path.startswith("/network-instance[name=mac-"):
            return op.value["protocols"]["bgp-vpn"]["bgp-instance"][0]["route-target"]


def test_rt_mismatch_changes_only_leaf2s_route_targets():
    cs = services.render(load("web-create"), SOT, fault="rt_mismatch")
    assert _rts(cs, "leaf1") == {
        "export-rt": "target:65000:10100",
        "import-rt": "target:65000:10100",
    }
    assert _rts(cs, "leaf2") == {
        "export-rt": "target:65000:1010100",
        "import-rt": "target:65000:1010100",
    }


def test_touch_underlay_adds_a_change_to_the_export_policy():
    cs = services.render(load("web-create"), SOT, fault="touch_underlay")
    extra = [o for o in cs.ops if "routing-policy" in o.path]
    assert [(o.device, o.path) for o in extra] == [
        ("leaf1", "/routing-policy/policy[name=export-loopbacks]/statement[name=99]")
    ]


def test_bad_vni_renders_an_out_of_range_vni():
    cs = services.render(load("web-create"), SOT, fault="bad_vni")
    vnis = {o.value["ingress"]["vni"] for o in cs.ops if "vxlan-interface" in o.path}
    assert vnis == {16777216}


@pytest.mark.parametrize(
    ("environ", "expected"),
    [
        ({}, None),
        ({"VCA_FAULT": "rt_mismatch", "VCA_LAB_FAULTS": "1"}, "rt_mismatch"),
    ],
)
def test_faults_come_from_the_environment(environ, expected):
    assert services.fault_from_env(environ) == expected


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"VCA_FAULT": "rt_mismatch"}, "VCA_LAB_FAULTS=1"),
        ({"VCA_FAULT": "rt_mismatch", "VCA_LAB_FAULTS": "yes"}, "VCA_LAB_FAULTS=1"),
        ({"VCA_FAULT": "drop_tables", "VCA_LAB_FAULTS": "1"}, "unknown fault"),
    ],
)
def test_a_fault_without_the_lab_switch_or_unknown_is_refused(environ, message):
    with pytest.raises(RenderError, match=message):
        services.fault_from_env(environ)
