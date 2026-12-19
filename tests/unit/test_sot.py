import shutil
from pathlib import Path

import pytest
import yaml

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
