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


class FakeClient:
    def __init__(self, node, calls):
        self.node, self.calls = node, calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def get(self, patterns, type="ALL"):
        self.calls.append((self.node, patterns[0], type))
        return [("/answer", {"from": self.node})]


def test_record_gnmi_writes_each_catalog_pattern_of_each_node_role(offline_root):
    from vca import paths

    calls = []
    out = offline_root / "fixtures"
    written = vca_dev.record_gnmi(
        offline_root, out, ["spine1", "leaf3"], lambda root, node: FakeClient(node, calls)
    )
    want = [(n, s) for n, role in (("spine1", "spine"), ("leaf3", "leaf")) for s in paths.PATHS
            if role in s.roles]  # fmt: skip
    assert [(n, p) for n, p, _ in calls] == [(n, s.pattern) for n, s in want]
    assert {t for _, p, t in calls if p == paths.by_name("ni_config").pattern} == {"CONFIG"}
    assert {t for _, p, t in calls if p == paths.by_name("imet").pattern} == {"ALL"}
    assert sorted(p.name for p in written) == sorted(f"{n}-{s.name}.json" for n, s in want)
    saved = (out / "leaf3-vxlan_interfaces.json").read_text()
    assert '"pattern": "/tunnel-interface[name=vxlan1]/vxlan-interface[index=*]"' in saved
