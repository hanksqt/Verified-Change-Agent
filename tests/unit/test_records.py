"""Change records: run/changes/<change_id>/record.json, rewritten whole after every move."""

import json
import uuid

import pytest

from vca.agents.change import records
from vca.agents.change.statemachine import State, TransitionError

pytestmark = pytest.mark.unit


def fresh(tmp_path, **fields):
    return records.new(tmp_path, change_id=str(uuid.uuid7()), task_id="t1", context_id="c1",
                       requester="operator", request="delete segment web", brain="scripted",
                       **fields)  # fmt: skip


def stored(tmp_path, change_id) -> dict:
    return json.loads((tmp_path / "run/changes" / change_id / "record.json").read_text())


def test_a_new_record_is_received_and_stored(tmp_path):
    record = fresh(tmp_path, trace_id="ab" * 16)
    saved = stored(tmp_path, record.change_id)
    assert saved["state"] == "RECEIVED" and set(saved["timestamps"]) == {"RECEIVED"}
    assert saved["request"] == "delete segment web" and saved["trace_id"] == "ab" * 16
    assert records.load(tmp_path, record.change_id) == record


def test_a_second_record_for_the_same_change_is_refused(tmp_path):
    record = fresh(tmp_path)
    with pytest.raises(records.RecordError, match="already has a record"):
        records.new(tmp_path, change_id=record.change_id, task_id="t2", context_id="c2",
                    requester="operator", request="other", brain="scripted")  # fmt: skip
    assert stored(tmp_path, record.change_id)["task_id"] == "t1"


def test_each_move_stamps_its_state_and_stores_its_fields(tmp_path):
    record = fresh(tmp_path)
    record = records.move(tmp_path, record, State.PLANNING, intent={"type": "l2_segment"})
    record = records.move(tmp_path, record, State.REJECTED, reason="P1 failed: vlan_in_use")
    saved = stored(tmp_path, record.change_id)
    assert saved["state"] == "REJECTED" and saved["reason"] == "P1 failed: vlan_in_use"
    assert saved["intent"] == {"type": "l2_segment"}
    assert set(saved["timestamps"]) == {"RECEIVED", "PLANNING", "REJECTED"}
    assert list((tmp_path / "run/changes" / record.change_id).iterdir())[0].name == "record.json"


def test_a_forbidden_move_raises_and_writes_nothing(tmp_path):
    record = fresh(tmp_path)
    before = stored(tmp_path, record.change_id)
    with pytest.raises(TransitionError, match="RECEIVED cannot move to CONFIRMED"):
        records.move(tmp_path, record, State.CONFIRMED)
    assert stored(tmp_path, record.change_id) == before


def test_a_move_from_a_stale_copy_is_refused(tmp_path):
    """The expiry timer and an approval can race: whoever moves second must not win."""
    record = fresh(tmp_path)
    awaiting = records.move(tmp_path, record, State.PLANNING)
    records.move(tmp_path, awaiting, State.REJECTED, reason="P1 failed")
    with pytest.raises(TransitionError, match="is REJECTED now, not PLANNING"):
        records.move(tmp_path, awaiting, State.PRECHECK)
    assert stored(tmp_path, record.change_id)["state"] == "REJECTED"


def test_a_field_the_record_does_not_have_is_refused(tmp_path):
    record = fresh(tmp_path)
    with pytest.raises(ValueError, match="approval_token"):
        records.move(tmp_path, record, State.PLANNING, approval_token="x")
    assert stored(tmp_path, record.change_id)["state"] == "RECEIVED"


def test_all_records_lists_every_readable_record_oldest_first(tmp_path):
    first, second = fresh(tmp_path), fresh(tmp_path)
    junk = tmp_path / "run/changes" / str(uuid.uuid7())
    junk.mkdir()
    (junk / "record.json").write_text("{not json")
    assert [r.change_id for r in records.all_records(tmp_path)] == [
        first.change_id,
        second.change_id,
    ]


def test_load_names_a_missing_record(tmp_path):
    change_id = str(uuid.uuid7())
    with pytest.raises(records.RecordError, match=f"no record for change {change_id}"):
        records.load(tmp_path, change_id)
