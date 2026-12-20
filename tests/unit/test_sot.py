import shutil
from pathlib import Path

import pytest
import yaml

from vca import intent as intent_module
from vca import sot

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def root(tmp_path):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    return tmp_path


def edit_fabric(root, change):
    path = root / "sot" / "fabric.yaml"
    data = yaml.safe_load(path.read_text())
    change(data)
    path.write_text(yaml.safe_dump(data))


def test_the_repo_source_of_truth_loads():
    loaded = sot.load(REPO)
    assert loaded.fabric["devices"]["leaf1"]["asn"] == 65101
    assert loaded.baseline["users"]["vca-ro"]["role"] == "vca-read"


def test_a_link_to_an_unknown_device_names_the_link_and_device(root):
    edit_fabric(root, lambda d: d["links"][0].update(b="leaf9:ethernet-1/49"))
    with pytest.raises(sot.SotError, match=r"L1.*leaf9"):
        sot.load(root)


def test_a_schema_violation_names_the_field_path(root):
    edit_fabric(root, lambda d: d["devices"]["leaf1"].update(asn="65101x"))
    with pytest.raises(sot.SotError, match=r"devices/leaf1/asn"):
        sot.load(root)


def test_an_address_that_is_not_a_valid_prefix_names_the_link(root):
    edit_fabric(root, lambda d: d["links"][1].update(a_ip="192.168.12.300/30"))
    with pytest.raises(sot.SotError, match=r"L2.*192\.168\.12\.300/30"):
        sot.load(root)


def test_a_profile_naming_an_unknown_device_fails(root):
    edit_fabric(root, lambda d: d["profiles"]["mini"].append("spine9"))
    with pytest.raises(sot.SotError, match=r"mini.*spine9"):
        sot.load(root)


def test_switch_roles_put_spines_first_and_follow_a_profile():
    fabric = sot.load(REPO).fabric
    assert sot.switch_roles(fabric) == {
        "spine1": "spine",
        "spine2": "spine",
        "leaf1": "leaf",
        "leaf2": "leaf",
        "leaf3": "leaf",
    }
    mini = fabric["profiles"]["mini"]
    assert sot.switch_roles(fabric, mini) == {"spine1": "spine", "leaf1": "leaf", "leaf2": "leaf"}


def _sot_copy(tmp_path):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    return tmp_path


WEB = {
    "type": "l2_segment",
    "action": "create",
    "name": "web",
    "vlan": 100,
    "members": [{"device": "leaf1", "port": "ethernet-1/1"}],
}


def test_services_are_saved_loaded_and_removed(tmp_path):
    from vca.intent import parse_intent

    root = _sot_copy(tmp_path)
    assert sot.load(root).services == {}
    sot.save_service(root, parse_intent(WEB))
    loaded = sot.load(root).services
    assert list(loaded) == ["web"]
    assert (loaded["web"].vni, loaded["web"].members[0].port) == (10100, "ethernet-1/1")
    assert sot.load(root).placement == {"web": ["leaf1"]}
    sot.remove_service(root, "web")
    assert sot.load(root).services == {}


def test_a_segment_keeps_its_placement_after_its_last_port_on_a_leaf_goes(tmp_path):
    from vca.intent import parse_intent

    root = _sot_copy(tmp_path)
    two = WEB | {"members": WEB["members"] + [{"device": "leaf2", "port": "ethernet-1/1"}]}
    sot.save_service(root, parse_intent(two))
    sot.save_service(root, parse_intent(WEB), placement=sot.load(root).placement["web"])
    assert sot.load(root).placement == {"web": ["leaf1", "leaf2"]}


@pytest.mark.parametrize(
    ("file", "data", "message"),
    [
        ("other.yaml", WEB, "named after"),
        ("web.yaml", WEB | {"action": "delete"}, "create intent"),
        ("web.yaml", {"type": "spine_drain", "spine": "spine1"}, "create intent"),
        ("web.yaml", WEB | {"vlan": 1}, "vlan"),
    ],
)
def test_a_bad_service_file_is_refused_with_its_name(tmp_path, file, data, message):
    root = _sot_copy(tmp_path)
    (root / "sot" / "services" / file).write_text(yaml.safe_dump(data))
    with pytest.raises(sot.SotError, match=f"{file}.*{message}"):
        sot.load(root)


def _intent(name):
    return intent_module.parse_intent(
        yaml.safe_load((REPO / "tests/fixtures/intents" / f"{name}.yaml").read_text())
    )


@pytest.fixture
def copied(tmp_path):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    return tmp_path


def test_a_confirmed_create_and_delete_keep_sot_services_in_step(copied):
    sot.record_change(copied, _intent("web-create"))
    assert set(sot.load(copied).services) == {"web"}
    sot.record_change(copied, _intent("web-delete"))
    assert sot.load(copied).services == {}


def test_attach_adds_the_member_and_detach_keeps_the_leaf_in_placement(copied):
    sot.record_change(copied, _intent("app-create"))
    sot.record_change(copied, _intent("app-detach-leaf1"))
    current = sot.load(copied)
    assert [(m.device, m.port) for m in current.services["app"].members] == [
        ("leaf3", "ethernet-1/1")
    ]
    assert current.placement["app"] == ["leaf1", "leaf3"]  # the MAC-VRF outlives the detach
    sot.record_change(copied, _intent("app-attach-leaf1"))
    members = sot.load(copied).services["app"].members
    assert [(m.device, m.port) for m in members] == [
        ("leaf3", "ethernet-1/1"),
        ("leaf1", "ethernet-1/2"),
    ]


def test_a_confirmed_drain_is_recorded_until_the_undrain(copied):
    assert sot.load(copied).drained == frozenset()
    sot.record_change(copied, _intent("spine1-drain"))
    assert sot.load(copied).drained == {"spine1"}
    assert yaml.safe_load((copied / "sot" / "drained.yaml").read_text()) == {"spines": ["spine1"]}
    sot.record_change(copied, _intent("spine1-undrain"))
    assert sot.load(copied).drained == frozenset()
    assert not (copied / "sot" / "drained.yaml").exists()


@pytest.mark.parametrize(
    ("data", "message"),
    [({"spines": ["leaf1"]}, "drained.yaml: leaf1 is not a spine"),
     ({"spines": "spine1"}, "drained.yaml: spines must list spine names"),
     ({"spines": ["spine1"], "since": "today"}, "drained.yaml: only spines may be set")],
)  # fmt: skip
def test_a_bad_drained_file_is_refused_with_its_name(copied, data, message):
    (copied / "sot" / "drained.yaml").write_text(yaml.safe_dump(data))
    with pytest.raises(sot.SotError, match=message):
        sot.load(copied)
