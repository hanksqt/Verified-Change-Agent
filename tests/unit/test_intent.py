import json
import uuid
from pathlib import Path

import pytest
from pydantic import ValidationError

from vca import intent

SCHEMA = Path(__file__).resolve().parents[2] / "schemas" / "intent.schema.json"
WEB = {
    "type": "l2_segment",
    "action": "create",
    "name": "web",
    "vlan": 100,
    "members": [
        {"device": "leaf1", "port": "ethernet-1/1"},
        {"device": "leaf2", "port": "ethernet-1/1"},
    ],
}
TENANT = {
    "type": "l3_tenant",
    "action": "create",
    "name": "tenant-a",
    "l3_vni": 50001,
    "segments": ["web", "app"],
    "gateways": {"web": "10.100.0.1/24", "app": "10.200.0.1/24"},
}


def test_an_l2_segment_gets_its_vni_evi_and_names_from_the_catalog_rules():
    web = intent.parse_intent(WEB)
    assert (web.vni, intent.l2_evi(web), intent.mac_vrf(web.name)) == (10100, 100, "mac-web")
    assert intent.route_target(65000, web.vni) == "target:65000:10100"


def test_an_l3_tenant_number_sets_its_vxlan_index_and_evi():
    tenant = intent.parse_intent(TENANT)
    assert (intent.l3_index(tenant.l3_vni), intent.ip_vrf(tenant.name)) == (501, "ipvrf-tenant-a")


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"vlan": 1}, "greater than or equal to 2"),
        ({"vlan": 4001}, "less than or equal to 4000"),
        ({"vni": 9999}, "greater than or equal to 10000"),
        ({"vni": 16777216}, "less than or equal to 19999"),
        ({"name": "Web"}, "pattern"),
        ({"name": "mac-web"}, "must not start with"),
        ({"members": []}, "at least 1"),
        (
            {"members": [{"device": f"leaf{i}", "port": "ethernet-1/1"} for i in range(4)]},
            "at most 3",
        ),
        ({"members": [{"device": "leaf1", "port": "eth1"}]}, "pattern"),
        ({"members": [{"device": "leaf1", "port": "ethernet-1/1"}] * 2}, "twice"),
        ({"action": "update"}, "create"),
        ({"extra": 1}, "Extra inputs"),
        ({"change_id": str(uuid.uuid4())}, "UUIDv7"),
        ({"reason": "x" * 501}, "at most 500"),
    ],
)
def test_an_l2_segment_outside_the_rules_is_refused(change, message):
    with pytest.raises(ValidationError, match=message):
        intent.parse_intent(WEB | change)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"l3_vni": 49999}, "greater than or equal to 50000"),
        ({"l3_vni": 60000}, "less than or equal to 59999"),
        ({"gateways": {"web": "10.100.0.1/24"}}, "one gateway per segment"),
        ({"gateways": {"web": "10.100.0.0/24", "app": "10.200.0.1/24"}}, "host address"),
        ({"segments": ["web", "web"]}, "twice"),
        ({"name": "ipvrf-a"}, "must not start with"),
    ],
)
def test_an_l3_tenant_outside_the_rules_is_refused(change, message):
    with pytest.raises(ValidationError, match=message):
        intent.parse_intent(TENANT | change)


def test_every_intent_type_parses_and_carries_the_common_fields():
    change_id = str(uuid.uuid7())
    common = {"change_id": change_id, "requested_by": "hank", "reason": "ticket 7"}
    for data in (
        WEB,
        TENANT,
        {"type": "port_attach", "segment": "web", "device": "leaf3", "port": "ethernet-1/3"},
        {"type": "port_detach", "segment": "web", "device": "leaf3", "port": "ethernet-1/3"},
        {"type": "spine_drain", "spine": "spine1"},
        {"type": "spine_undrain", "spine": "spine1"},
        {
            "type": "l3_out",
            "tenant": "tenant-a",
            "device": "leaf3",
            "port": "ethernet-1/10",
            "local_ip": "172.16.10.1/30",
            "peer_ip": "172.16.10.2",
            "peer_as": 65500,
        },
    ):
        parsed = intent.parse_intent(data | common)
        assert parsed.type == data["type"]
        assert (parsed.change_id, parsed.requested_by) == (change_id, "hank")


def test_an_unknown_type_is_refused():
    with pytest.raises(ValidationError, match="does not match any of the expected tags"):
        intent.parse_intent({"type": "delete_everything"})


def test_the_committed_schema_matches_the_models():
    assert json.loads(SCHEMA.read_text()) == intent.json_schema()
