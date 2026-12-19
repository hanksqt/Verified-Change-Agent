import shutil
from pathlib import Path

import pytest

from vca.cli import vca_dev

REPO = Path(__file__).resolve().parents[2]
WEB = REPO / "tests" / "fixtures" / "intents" / "web-create.yaml"


@pytest.fixture
def offline_root(tmp_path):
    # Only the SoT: no .secrets/ and no lab CA, so no device client can be built from here.
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    return tmp_path


@pytest.mark.parametrize(
    ("pair", "message"),
    [(("leaf1", "10.0.0.1"), "leaf1 is not a lab host"), (("h1", "h2; rm -r /"), "IPv4")],
)
def test_apply_raw_checks_ping_targets_before_touching_any_device(offline_root, pair, message):
    with pytest.raises(vca_dev.ApplyError, match=message):
        vca_dev.apply_raw(offline_root, vca_dev.load_intent(WEB), pings=[pair])
