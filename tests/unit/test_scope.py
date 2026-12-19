"""The diff-scope guard (P3) against diffs recorded from SR Linux 26.7.2."""

import dataclasses
import json
from pathlib import Path

import pytest
import yaml

from vca import sot
from vca.intent import parse_intent
from vca.render import scope

REPO = Path(__file__).resolve().parents[2]
DIFFS = json.loads((REPO / "tests" / "fixtures" / "srl-26.7.2" / "diffs.json").read_text())
SOT = sot.load(REPO)


def load(name):
    return parse_intent(
        yaml.safe_load((REPO / "tests" / "fixtures" / "intents" / f"{name}.yaml").read_text())
    )


WEB, APP, TENANT = load("web-create"), load("app-create"), load("tenant-a-create")
LIVE = dataclasses.replace(
    SOT,
    services={"web": WEB, "app": APP},
    placement={"web": ["leaf1", "leaf2"], "app": ["leaf1", "leaf3"]},
)
CASES = {
    "web-create": ("web-create", SOT),
    "app-create": ("app-create", SOT),
    "spine1-drain": ("spine1-drain", SOT),
    "spine1-undrain": ("spine1-undrain", SOT),
    "tenant-a-create": ("tenant-a-create", LIVE),
    "web-delete": ("web-delete", LIVE),
    "app-detach-leaf1": ("app-detach-leaf1", LIVE),
}


def test_the_diff_parser_turns_cli_lines_into_paths():
    text = (
        "      interface irb0 {\n"
        "+         subinterface 100 {\n"
        "+             admin-state enable\n"
        "+             export-policy [\n"
        "+                 a\n"
        "+             ]\n"
        "+         }\n"
        "      }\n"
        '-     network-instance "mac-web" {\n'
        "-     }\n"
    )
    assert scope.diff_changes(text) == [
        (("interface irb0", "subinterface 100"), True),
        (("interface irb0", "subinterface 100", "admin-state"), False),
        (("interface irb0", "subinterface 100", "export-policy"), False),
        (("interface irb0", "subinterface 100", "export-policy"), False),
        (("network-instance mac-web",), True),
    ]


@pytest.mark.parametrize("name", CASES)
def test_every_recorded_diff_of_a_rendered_change_is_in_scope(name):
    intent_name, context = CASES[name]
    assert scope.check_scope(load(intent_name), DIFFS[name], context) == []


def test_touch_underlay_is_out_of_scope_and_names_the_policy_path():
    found = scope.check_scope(WEB, DIFFS["web-create+touch_underlay"], SOT)
    assert found
    assert all(v.startswith("leaf1: routing-policy / policy export-loopbacks") for v in found)


def test_a_device_outside_the_change_may_show_no_diff():
    found = scope.check_scope(
        WEB, DIFFS["web-create"] | {"leaf3": DIFFS["app-create"]["leaf3"]}, SOT
    )
    assert found == ["leaf3: not part of this change but its diff changes config"]
    assert (
        scope.check_scope(
            WEB, DIFFS["web-create"] | {"leaf3": "      interface ethernet-1/1 {\n      }\n"}, SOT
        )
        == []
    )


def test_another_services_subtree_or_system_is_out_of_scope():
    sneaky = (
        "      network-instance mac-app {\n"
        "+         admin-state disable\n"
        "      }\n"
        "      system {\n"
        "+         name {\n"
        "+             host-name x\n"
        "+         }\n"
        "      }\n"
    )
    found = scope.check_scope(WEB, {"leaf1": sneaky}, SOT)
    assert found == [
        "leaf1: network-instance mac-app / admin-state",
        "leaf1: system / name",
        "leaf1: system / name / host-name",
    ]


def test_a_drain_may_touch_only_its_spines_two_admin_states():
    drain = load("spine1-drain")
    assert scope.check_scope(drain, {"spine2": DIFFS["spine1-drain"]["spine1"]}, SOT) == [
        "spine2: not part of this change but its diff changes config"
    ]
    close = "\n" + " " * 18 + "}\n" + " " * 18 + "group underlay"
    leaf = "+" + " " * 21
    extra = DIFFS["spine1-drain"]["spine1"].replace(
        f"{leaf}admin-state disable{close}", f"{leaf}admin-state disable\n{leaf}peer-as 1{close}"
    )
    assert scope.check_scope(drain, {"spine1": extra}, SOT) == [
        "spine1: network-instance default / protocols / bgp / group overlay / peer-as"
    ]


def test_a_tenant_over_an_unknown_segment_is_a_violation_not_a_crash():
    assert scope.check_scope(TENANT, DIFFS["tenant-a-create"], SOT) == ["no segment named web"]
