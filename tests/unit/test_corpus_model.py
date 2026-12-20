"""The 16 scenarios of Appendix A as corpus/scenarios/*.yaml, and the loader's refusals."""

import asyncio
import shutil
from collections import Counter
from pathlib import Path

import pytest

from vca.agents.brains.scripted import ScriptedBrain
from vca.corpus import model
from vca.intent import parse_intent
from vca.render.services import FAULTS

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
SCENARIOS = REPO / "corpus" / "scenarios"


@pytest.fixture(scope="module")
def corpus():
    return model.load_all(SCENARIOS)


def test_the_corpus_is_s01_to_s16_in_order(corpus):
    assert [s.id for s in corpus] == [f"S{n:02d}" for n in range(1, 17)]


def test_the_counts_are_those_of_appendix_a(corpus):
    ends = Counter(s.expect.final_state for s in corpus)
    assert ends == {"CONFIRMED": 6, "ROLLED_BACK": 1, "ROLLED_BACK_BY_DEVICE": 1, "REJECTED": 6,
                    "EXPIRED": 1, "DRIFT_REPORTED": 1}  # fmt: skip
    quiet = [s.id for s in corpus if s.expect.device_writes is False]
    assert quiet == [f"S{n:02d}" for n in range(9, 16)]
    assert [s.id for s in corpus if s.expect.baseline_after] == ["S01", "S02"]
    assert [s.id for s in corpus if s.expect.device_writes is None] == ["S16"]


def test_each_failure_scenario_names_the_check_and_reason_appendix_a_gives(corpus):
    by_id = {s.id: s for s in corpus}
    assert by_id["S01"].expect.checks == {"P1": "pass", "P2": "pass", "P3": "pass",
                                               "P4": "pass", "P5": "pass", "C3": "fail",
                                               "C4": "fail"}  # fmt: skip
    assert {k: v for k, v in by_id["S02"].expect.checks.items() if k.startswith("C")} == {
        f"C{n}": "not_run" for n in range(1, 8)
    }
    assert by_id["S09"].expect.reasons == {"P1": ["vlan_in_use"]}
    assert by_id["S10"].expect.reasons == {"P1": ["not_a_leaf"]}
    assert by_id["S11"].expect.reasons == {"P1": ["uplink_port"]}
    assert by_id["S12"].expect.checks["P2"] == "pass"
    assert by_id["S12"].expect.reasons == {
        "P3": ["out_of_scope", "routing-policy / policy export-loopbacks / statement 99"]
    }
    assert by_id["S13"].expect.reasons["P2"][0] == "device_validation"
    assert by_id["S16"].expect.reasons == {"leaf2": ["/interface[name=ethernet-1/1]/description"]}


def test_each_scenario_drives_the_agent_the_way_appendix_a_says(corpus):
    by_id = {s.id: s for s in corpus}
    assert {s.id: s.env for s in corpus if s.env} == {
        "S01": {"VCA_FAULT": "rt_mismatch"}, "S12": {"VCA_FAULT": "touch_underlay"},
        "S13": {"VCA_FAULT": "bad_vni"}}  # fmt: skip
    assert {s.id: s.action for s in corpus if s.action != "none"} == {
        "S02": "kill_change_agent_after_apply",
        "S06": "continuous_ping",
        "S16": "manual_edit",
    }
    assert [s.id for s in corpus if s.approval == "approve"] == [f"S0{n}" for n in range(1, 9)]
    assert (by_id["S14"].approval, by_id["S15"].approval) == ("reject", "wrong_hash")
    assert by_id["S16"].request is None


def test_every_request_is_a_sentence_the_scripted_brain_parses_into_an_intent(corpus):
    brain = ScriptedBrain(REPO)
    kinds = [parse_intent(asyncio.run(brain.intent(s.request))).type for s in corpus if s.request]
    assert Counter(kinds) == {"l2_segment": 8, "l3_tenant": 1, "spine_drain": 1,
                              "spine_undrain": 1, "port_detach": 1, "port_attach": 3}  # fmt: skip


def test_requires_names_only_earlier_scenarios(corpus):
    order = [s.id for s in corpus]
    for s in corpus:
        assert all(order.index(r) < order.index(s.id) for r in s.requires), s.id
    assert {s.id: s.requires for s in corpus}["S05"] == ["S03", "S04"]


def bad_corpus(tmp_path, name, old, new):
    folder = tmp_path / "scenarios"
    shutil.copytree(SCENARIOS, folder)
    path = next(folder.glob(f"{name}-*.yaml"))
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))
    return folder


@pytest.mark.parametrize(
    ("name", "old", "new", "reason"),
    [("S03", "approval: approve", "approval: maybe", "approval"),
     ("S03", "title:", "colour: red\ntitle:", "colour"),
     ("S03", "id: S03", "id: S04", "id S04 does not match the file name"),
     ("S05", "requires: [S03, S04]", "requires: [S03, S07]", "S07 is not an earlier scenario"),
     ("S12", "VCA_FAULT: touch_underlay", "VCA_FAULT: melt", "unknown fault 'melt'"),
     ("S12", "VCA_FAULT: touch_underlay", "VCA_LAB_FAULTS: '1'", "only VCA_FAULT")],
)  # fmt: skip
def test_a_scenario_file_that_breaks_the_contract_is_refused_by_name(tmp_path, name, old, new,
                                                                     reason):  # fmt: skip
    with pytest.raises(model.ScenarioError) as e:
        model.load_all(bad_corpus(tmp_path, name, old, new))
    assert name in str(e.value) and reason in str(e.value)


def test_an_empty_folder_is_refused(tmp_path):
    with pytest.raises(model.ScenarioError, match="no scenario"):
        model.load_all(tmp_path)


def test_faults_named_by_the_corpus_are_the_renderers(corpus):
    assert {s.env["VCA_FAULT"] for s in corpus if s.env} == set(FAULTS)


def test_two_files_with_one_id_are_refused(tmp_path):
    folder = tmp_path / "scenarios"
    shutil.copytree(SCENARIOS, folder)
    shutil.copy(folder / "S03-create-web.yaml", folder / "S03-create-web-again.yaml")
    with pytest.raises(model.ScenarioError, match="id S03 is used twice"):
        model.load_all(folder)
