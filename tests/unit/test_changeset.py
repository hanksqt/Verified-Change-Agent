import hashlib

import pytest
from pydantic import ValidationError

from vca import changeset, intent

DRAIN = intent.parse_intent({"type": "spine_drain", "spine": "spine1"})
GROUP = "/network-instance[name=default]/protocols/bgp/group[group-name={}]/admin-state"


def op(device, path, value="disable", action="update"):
    return {"device": device, "op": action, "path": path, "value": value}


def test_ops_are_sorted_by_device_then_path_whatever_the_input_order():
    cs = changeset.ChangeSet.of(
        [
            op("spine1", GROUP.format("underlay")),
            op("leaf1", "/a"),
            op("spine1", GROUP.format("overlay")),
        ]
    )
    assert [(o.device, o.path) for o in cs.ops] == [
        ("leaf1", "/a"),
        ("spine1", GROUP.format("overlay")),
        ("spine1", GROUP.format("underlay")),
    ]
    assert cs.devices() == ["leaf1", "spine1"]
    assert cs.ops_for("spine1")[0] == ("update", GROUP.format("overlay"), "disable")
    assert cs.as_dicts()[0] == {"device": "leaf1", "op": "update", "path": "/a", "value": "disable"}


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        (op("leaf1", "/a", action="merge"), "update"),
        (op("leaf1", "/a", value=None), "needs a value"),
        (op("leaf1", "/a", action="delete"), "carries no value"),
        (op("leaf1", "a"), "start with /"),
        (op("leaf1", "/a[name=x"), "missing ']'"),
    ],
)
def test_a_malformed_op_is_refused(bad, message):
    with pytest.raises((ValidationError, ValueError), match=message):
        changeset.ChangeSet.of([bad])


def test_the_same_path_twice_on_one_device_is_refused():
    with pytest.raises(ValueError, match="twice"):
        changeset.ChangeSet.of([op("leaf1", "/a"), op("leaf1", "/a", value="enable")])


def test_canonical_json_follows_rfc_8785():
    assert changeset.canonical({"b": 1, "a": [1.0, "é", None, True]}) == (
        b'{"a":[1,"\xc3\xa9",null,true],"b":1}'
    )


def test_the_plan_hash_is_sha256_of_the_canonical_plan():
    cs = changeset.ChangeSet.of([op("spine1", "/x")])
    expected = hashlib.sha256(
        b'{"changeset":[{"device":"spine1","op":"update","path":"/x","value":"disable"}],'
        b'"device_diffs":{"spine1":"+ x"},'
        b'"intent":{"change_id":null,"reason":"","requested_by":null,"spine":"spine1",'
        b'"type":"spine_drain"}}'
    ).hexdigest()
    digest = changeset.plan_hash(DRAIN, cs, {"spine1": "+ x"})
    assert digest == expected
    assert changeset.short(digest) == expected[:12]


def test_any_change_to_intent_ops_or_diffs_changes_the_hash():
    cs = changeset.ChangeSet.of([op("spine1", "/x")])
    base = changeset.plan_hash(DRAIN, cs, {"spine1": "+ x"})
    other_intent = intent.parse_intent({"type": "spine_drain", "spine": "spine2"})
    assert (
        len(
            {
                base,
                changeset.plan_hash(other_intent, cs, {"spine1": "+ x"}),
                changeset.plan_hash(
                    DRAIN, changeset.ChangeSet.of([op("spine1", "/y")]), {"spine1": "+ x"}
                ),
                changeset.plan_hash(DRAIN, cs, {"spine1": "+ y"}),
            }
        )
        == 4
    )
