from pathlib import Path

import pytest

from vca import sot
from vca.render.baseline import render_startup

REPO = Path(__file__).resolve().parents[2]
GOLDEN = REPO / "tests" / "fixtures" / "startup"
PASSWORDS = {"vca-rw": "TestRwPassword1", "vca-ro": "TestRoPassword1"}


@pytest.fixture(scope="module")
def files():
    return render_startup(sot.load(REPO), PASSWORDS)


# The goldens are the lines validated with `commit validate` on a 26.7.2 node (docs/srl-notes.md).
@pytest.mark.parametrize("name", ["leaf1.cli", "spine1.cli", "wan1.conf"])
def test_rendered_file_matches_the_device_validated_golden(files, name):
    assert files[name] == (GOLDEN / name).read_text()


def test_every_switch_and_wan1_get_a_file_and_hosts_do_not(files):
    assert sorted(files) == [
        "leaf1.cli",
        "leaf2.cli",
        "leaf3.cli",
        "spine1.cli",
        "spine2.cli",
        "wan1.conf",
    ]


def test_border_leaf_host_ports_include_the_l3out_port_without_an_address(files):
    lines = files["leaf3.cli"].splitlines()
    assert "set / interface ethernet-1/10 vlan-tagging true" in lines
    assert not any("172.16.10.1" in line for line in lines)


def test_a_missing_password_names_the_user():
    with pytest.raises(ValueError, match="vca-ro"):
        render_startup(sot.load(REPO), {"vca-rw": "x1"})
