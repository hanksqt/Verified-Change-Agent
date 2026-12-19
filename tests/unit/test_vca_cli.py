import json
import shutil
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from vca import sot
from vca.checks import snapshot
from vca.checks.core import CheckResult
from vca.checks.probe import PingResult
from vca.cli import vca
from vca.device.jsonrpc import JsonRpcError
from vca.device.values import Entry

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
CHANGE = "01a29095-8caf-72c0-8f67-0447bb1fac41"
MINI = ["spine1", "leaf1", "leaf2"]  # recorded with services, and a Containerlab profile


class Prober:
    def ping(self, host, target):
        return PingResult(host, target, 3, 3)

    def ping_large(self, host, target):
        return PingResult(host, target, 1, 1)


@pytest.fixture
def lab(tmp_path, monkeypatch, recorded):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(vca, "lab_reader", lambda root: recorded("services"))
    monkeypatch.setattr(vca, "prober", lambda fabric: Prober())
    monkeypatch.setattr(vca, "device_diffs", lambda root, cs: dict.fromkeys(cs.devices(), ""))
    return tmp_path


def invoke(*args):
    return CliRunner().invoke(vca.app, [str(a) for a in args])


def test_the_table_has_one_line_per_check():
    results = [
        CheckResult(id="P1", status="pass", summary="fits", evidence={}),
        CheckResult(id="P3", status="skip", summary="no diffs", evidence={}),
        CheckResult(id="C7", status="fail", summary="leaf3 moved", evidence={}),
    ]
    assert vca.table(results) == "P1  PASS  fits\nP3  SKIP  no diffs\nC7  FAIL  leaf3 moved"


def test_verify_pre_runs_p1_p3_p4_p5_and_writes_the_snapshot(lab):
    db = {"type": "l2_segment", "action": "create", "name": "db", "vlan": 300,
          "members": [{"device": "leaf1", "port": "ethernet-1/1"},
                      {"device": "leaf2", "port": "ethernet-1/1"}]}  # fmt: skip
    (lab / "db.yaml").write_text(yaml.safe_dump(db))
    done = invoke("verify", "pre", "db.yaml", "--profile", "mini", "--json")
    assert done.exit_code == 0, done.output
    results = json.loads(done.output)
    assert [(r["id"], r["status"]) for r in results] == [
        ("P1", "pass"), ("P3", "pass"), ("P4", "pass"), ("P5", "pass"),
    ]  # fmt: skip
    assert Path(results[3]["evidence"]["path"]).parent == lab / "run" / "snapshots"


def test_verify_pre_exits_1_when_a_check_fails(lab):
    done = invoke("verify", "pre", INTENTS / "web-create.yaml", "--profile", "mini")
    assert done.exit_code == 1
    assert "P1  FAIL  name_in_use: mac-web already exists on leaf1" in done.output


def baseline(lab, reader):
    before = sot.load(lab)  # no services yet: web is created after this snapshot
    return snapshot.save(snapshot.with_sot(snapshot.take(reader, before.fabric, MINI), before), lab)


def test_verify_post_passes_web_create_against_its_baseline(lab, recorded):
    path = baseline(lab, recorded("services"))
    (lab / "sot" / "services" / "web.yaml").write_text(  # what apply-raw records after the commit
        (INTENTS / "web-create.yaml").read_text() + "placement: [leaf1, leaf2]\n"
    )
    done = invoke("verify", "post", INTENTS / "web-create.yaml", "--baseline", path,
                  "--change-id", CHANGE)  # fmt: skip
    assert done.exit_code == 0, done.output
    assert [line[:8] for line in done.output.splitlines()] == [
        "C1  PASS", "C2  PASS", "C3  PASS", "C4  PASS", "C5  PASS", "C6  SKIP", "C7  PASS",
    ]  # fmt: skip


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--baseline", "missing.json", "--change-id", CHANGE], "no snapshot at missing.json"),
        (["--baseline", "missing.json", "--change-id", "nope"], "change id"),
    ],
)
def test_verify_post_refuses_a_missing_snapshot_or_a_bad_change_id(lab, args, message):
    done = invoke("verify", "post", INTENTS / "web-create.yaml", *args)
    assert done.exit_code == 1 and message in done.output


def test_an_intent_file_that_is_not_yaml_is_a_clear_error(lab):
    (lab / "bad.yaml").write_text("type: [unclosed")
    done = invoke("verify", "pre", "bad.yaml", "--profile", "mini")
    assert done.exit_code == 1 and "bad.yaml" in done.output


def test_verify_post_takes_the_newest_change_under_run_changes(lab, recorded, monkeypatch):
    path = baseline(lab, recorded("services"))
    for change in ("01a29095-0000-7000-8000-000000000000", CHANGE):
        (lab / "run" / "changes" / change).mkdir(parents=True)
    commits = recorded("services").read("leaf1", "commits")  # newest recorded id is 165
    ours = Entry({"id": "166"}, {"persist-id": CHANGE, "username": "vca-rw", "status": "complete"})
    after = recorded("services", answers={("leaf1", "commits"): [*commits, ours]})
    monkeypatch.setattr(vca, "lab_reader", lambda root: after)
    done = invoke("verify", "post", INTENTS / "web-create.yaml", "--baseline", path)
    assert done.exit_code == 0, done.output


def test_verify_post_without_a_change_id_or_a_change_is_refused(lab, recorded):
    path = baseline(lab, recorded("services"))
    done = invoke("verify", "post", INTENTS / "web-create.yaml", "--baseline", path)
    assert done.exit_code == 1 and "pass --change-id" in done.output


def test_a_baseline_without_the_sot_is_refused(lab, recorded):
    taken = snapshot.take(recorded("services"), sot.load(lab).fabric, MINI)
    path = snapshot.save(taken, lab)
    done = invoke("verify", "post", INTENTS / "web-create.yaml", "--baseline", path,
                  "--change-id", CHANGE)  # fmt: skip
    assert done.exit_code == 1 and "holds no SoT services" in done.output


def test_a_switch_that_cannot_diff_fails_p3_and_the_other_checks_still_run(lab, monkeypatch):
    def refuse(root, changeset):
        raise JsonRpcError("clab-vca-leaf2: connection refused")

    monkeypatch.setattr(vca, "device_diffs", refuse)
    done = invoke("verify", "pre", INTENTS / "app-create.yaml", "--profile", "mini")
    assert done.exit_code == 1
    lines = done.output.splitlines()
    assert (
        lines[1]
        == "P3  FAIL  P3 could not read the device diffs: clab-vca-leaf2: connection refused"
    )
    assert [line[:2] for line in lines] == ["P1", "P3", "P4", "P5"]
