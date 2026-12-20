"""The scripted brain: Appendix A.3 sentences to intents, anything else refused."""

import asyncio
import shutil
from pathlib import Path

import pytest
import yaml

from vca import intent, sot
from vca.agents.brains import BrainRefused, describe, joined
from vca.agents.brains.scripted import ScriptedBrain

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
WEB = "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"


def fixture(name):
    return yaml.safe_load((INTENTS / f"{name}.yaml").read_text())


def segment(name, vlan, *members):
    return {"type": "l2_segment", "action": "create", "name": name, "vlan": vlan,
            "members": [{"device": d, "port": p} for d, p in members]}  # fmt: skip


@pytest.fixture
def brain(tmp_path):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    return ScriptedBrain(tmp_path)


def parse(brain, text):
    return asyncio.run(brain.intent(text))


@pytest.mark.parametrize(
    ("text", "expected"),
    [  # every scripted sentence of Appendix A.1
        (WEB, fixture("web-create")),
        ("create segment app vlan 200 on leaf3 ethernet-1/1 and leaf1 ethernet-1/2",
         fixture("app-create")),
        ("create tenant tenant-a l3vni 50001 over web and app gateways web=10.100.0.1/24 "
         "app=10.200.0.1/24", fixture("tenant-a-create")),
        ("drain spine1", fixture("spine1-drain")),
        ("undrain spine1", fixture("spine1-undrain")),
        ("detach leaf1 ethernet-1/2 from segment app", fixture("app-detach-leaf1")),
        ("attach leaf1 ethernet-1/2 to segment app", fixture("app-attach-leaf1")),
        ("create segment web2 vlan 100 on leaf1 ethernet-1/1",
         segment("web2", 100, ("leaf1", "ethernet-1/1"))),
        ("create segment test vlan 300 on spine1 ethernet-1/1",
         segment("test", 300, ("spine1", "ethernet-1/1"))),
        ("create segment test vlan 300 on leaf1 ethernet-1/49",
         segment("test", 300, ("leaf1", "ethernet-1/49"))),
        ("create segment test vlan 300 on leaf3 ethernet-1/1",
         segment("test", 300, ("leaf3", "ethernet-1/1"))),
    ],
)  # fmt: skip
def test_each_scenario_sentence_parses_to_its_intent(brain, text, expected):
    assert parse(brain, text) == expected


def test_case_and_spacing_do_not_matter(brain):
    text = "  CREATE  Segment web VLAN 100\ton LEAF1 Ethernet-1/1   and leaf2 ethernet-1/1 \n"
    assert parse(brain, text) == fixture("web-create")


@pytest.mark.parametrize(
    ("text", "service", "expected"),
    [("delete segment web", "web-create", "web-delete"),
     ("delete tenant tenant-a", "tenant-a-create", "tenant-a-delete")],
)  # fmt: skip
def test_a_delete_takes_the_rest_of_the_service_from_the_sot(brain, tmp_path, text, service,
                                                             expected):  # fmt: skip
    if service == "tenant-a-create":
        sot.save_service(tmp_path, intent.parse_intent(fixture("web-create")))
        sot.save_service(tmp_path, intent.parse_intent(fixture("app-create")))
    sot.save_service(tmp_path, intent.parse_intent(fixture(service)))
    assert intent.parse_intent(parse(brain, text)) == intent.parse_intent(fixture(expected))


@pytest.mark.parametrize(
    ("text", "reason"),
    [("delete segment web", "segment web is not in the source of truth"),
     ("delete tenant web", "tenant web is not in the source of truth")],
)  # fmt: skip
def test_a_delete_of_something_not_in_the_sot_is_refused(brain, tmp_path, text, reason):
    sot.save_service(tmp_path, intent.parse_intent(fixture("web-create")))
    if "segment" in text:
        sot.remove_service(tmp_path, "web")
    with pytest.raises(BrainRefused, match=reason):
        parse(brain, text)


@pytest.mark.parametrize(
    "text",
    ["", "make me a sandwich", "create segment web vlan abc on leaf1 ethernet-1/1",
     "create segment web vlan 100 on leaf1", "drain", "drain spine1 now",
     "create l3out on leaf1 ethernet-1/3 local 192.0.2.1/30 peer 192.0.2.2 as 65010",
     f"{WEB}; delete segment app"],
)  # fmt: skip
def test_anything_else_is_refused(brain, text):
    with pytest.raises(BrainRefused, match="^I can only parse the documented commands$"):
        parse(brain, text)


def test_a_segment_given_two_gateways_is_refused(brain):
    text = ("create tenant t l3vni 50001 over web and app gateways web=10.100.0.1/24 "
            "web=10.9.9.1/24 app=10.200.0.1/24")  # fmt: skip
    with pytest.raises(BrainRefused, match="a segment has more than one gateway"):
        parse(brain, text)


def test_the_summary_names_the_change_its_devices_and_its_hash(brain):
    plan = {"plan_hash": "3f2a9c1b7d04" + "0" * 52, "devices": ["leaf1", "leaf2"]}
    text = asyncio.run(brain.summary(fixture("web-create"), plan))
    assert text == ("Create segment web (VLAN 100) on leaf1 ethernet-1/1 and leaf2 ethernet-1/1. "
                    "Changes leaf1 and leaf2. Plan hash 3f2a9c1b7d04.")  # fmt: skip


def test_the_explanation_names_each_failed_check(brain):
    postcheck = {"verdict": "FAIL", "checks": [
        {"id": "C1", "status": "pass", "summary": "running matches the plan"},
        {"id": "C3", "status": "fail", "summary": "leaf2 has no IMET route for VNI 10100"},
        {"id": "C4", "status": "fail", "summary": "h1 cannot reach h2"}]}  # fmt: skip
    text = asyncio.run(brain.explain({"postcheck": postcheck, "reason": "post-check failed"}))
    assert text == ("Rolled back because the post-check failed: C3 leaf2 has no IMET route for "
                    "VNI 10100; C4 h1 cannot reach h2.")  # fmt: skip


def test_without_failed_checks_the_explanation_gives_the_reason(brain):
    text = asyncio.run(brain.explain({"postcheck": None, "reason": "apply failed on leaf2"}))
    assert text == "Rolled back: apply failed on leaf2."


@pytest.mark.parametrize(
    ("name", "sentence"),
    [("web-delete", "Delete segment web (VLAN 100) from leaf1 ethernet-1/1 and leaf2 "
                    "ethernet-1/1."),
     ("tenant-a-create", "Create tenant tenant-a (L3 VNI 50001) over web and app, gateways "
                         "web=10.100.0.1/24 app=10.200.0.1/24."),
     ("app-attach-leaf1", "Attach leaf1 ethernet-1/2 to segment app."),
     ("app-detach-leaf1", "Detach leaf1 ethernet-1/2 from segment app."),
     ("spine1-drain", "Drain spine1."),
     ("spine1-undrain", "Undrain spine1.")],
)  # fmt: skip
def test_every_intent_type_is_described_in_one_sentence(name, sentence):
    assert describe(fixture(name)) == sentence


def test_three_items_are_joined_with_commas_and_a_last_and():
    assert joined(["leaf1", "leaf2", "leaf3"]) == "leaf1, leaf2 and leaf3"
