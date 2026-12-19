"""Phase 5 check: rendered services work on the lab, through vca-dev apply-raw.

Every change goes through plan_raw (P2 validate, P3 scope) and tx.py (commit confirmed). The module
starts from an empty sot/services/ and deletes what it created at the end.
"""

import os
import subprocess
import time
from pathlib import Path

import pytest

from vca import sot
from vca.cli import vca_dev, vca_lab
from vca.render import services

REPO = Path(__file__).resolve().parents[2]
INTENTS = REPO / "tests" / "fixtures" / "intents"
H2, H3, H4 = "10.100.0.12", "10.200.0.13", "10.200.0.14"
LEAF2_LOOPBACK = "10.0.0.2/32"


def apply(name, pings=(), must_fail=(), fault=None):
    wanted = vca_dev.load_intent(INTENTS / f"{name}.yaml")
    return vca_dev.apply_raw(REPO, wanted, list(pings), list(must_fail), 0.0, fault)


def config(node, path):
    with vca_dev.gnmi_client(REPO, node) as c:
        return c.get([path], type="CONFIG")


def next_hops(node, prefix):
    with vca_dev.gnmi_client(REPO, node) as c:
        route_path = (
            f"/network-instance[name=default]/route-table/ipv4-unicast/route[ipv4-prefix={prefix}]"
        )
        ((_, table),) = c.get([route_path])
        (route,) = table["route"]
        group_path = (
            "/network-instance[name=default]/route-table/"
            f"next-hop-group[index={route['next-hop-group']}]"
        )
        ((_, group),) = c.get([group_path])
        return len(group["next-hop"])


def poll(check, seconds=90):
    deadline = time.monotonic() + seconds
    while not check():
        assert time.monotonic() < deadline, "condition not met in time"
        time.sleep(2)


@pytest.fixture(scope="module", autouse=True)
def empty_services():
    assert sot.load(REPO).services == {}, "sot/services/ must be empty before this check"
    yield
    for name in ("tenant-a", "app", "web"):
        if name in sot.load(REPO).services:
            assert apply(f"{name}-delete") == "CONFIRMED"


def test_1_web_create_pings_and_delete_removes_it():
    assert apply("web-create", pings=[("h1", H2)]) == "CONFIRMED"
    assert apply("web-delete", must_fail=[("h1", H2)]) == "CONFIRMED"
    for node in ("leaf1", "leaf2"):
        for path in (
            "/interface[name=ethernet-1/1]/subinterface[index=100]",
            "/tunnel-interface[name=vxlan1]/vxlan-interface[index=100]",
            "/network-instance[name=mac-web]",
        ):
            assert config(node, path) == [], f"{node} {path}"
    assert "web" not in sot.load(REPO).services


def test_2_app_create_pings_h3_to_h4():
    assert apply("app-create", pings=[("h3", H4)]) == "CONFIRMED"


def test_3_tenant_a_routes_h1_to_h3():
    assert apply("web-create", pings=[("h1", H2)]) == "CONFIRMED"
    assert apply("tenant-a-create", pings=[("h1", H3)]) == "CONFIRMED"


def test_4_a_drained_spine_leaves_one_next_hop_and_undrain_restores_two():
    assert apply("spine1-drain", pings=[("h1", H2)]) == "CONFIRMED"
    poll(lambda: next_hops("leaf1", LEAF2_LOOPBACK) == 1)
    assert vca_dev.ping(REPO, "h1", H2, attempts=10)
    assert apply("spine1-undrain") == "CONFIRMED"
    poll(lambda: next_hops("leaf1", LEAF2_LOOPBACK) == 2)


def test_5_scope_holds_for_port_changes_and_catches_touch_underlay(monkeypatch):
    # S08 then S12: detach leaf1 ethernet-1/2 from app, then attach it again.
    assert apply("app-detach-leaf1", must_fail=[("h3", H4)]) == "CONFIRMED"
    assert sot.load(REPO).placement["app"] == ["leaf1", "leaf3"]
    monkeypatch.setenv("VCA_FAULT", "touch_underlay")
    monkeypatch.setenv("VCA_LAB_FAULTS", "1")
    fault = services.fault_from_env(os.environ)
    attach = vca_dev.load_intent(INTENTS / "app-attach-leaf1.yaml")
    with pytest.raises(vca_dev.ApplyError, match="P3 out_of_scope.*routing-policy"):
        vca_dev.plan_raw(REPO, attach, fault)
    assert apply("app-attach-leaf1", pings=[("h3", H4)]) == "CONFIRMED"


def test_render_command_prints_the_changeset():
    out = subprocess.run(  # noqa: S603
        ["uv", "run", "vca-dev", "render", str(INTENTS / "spine1-drain.yaml")],  # noqa: S607
        cwd=REPO, capture_output=True, text=True, check=True, timeout=60,
    ).stdout  # fmt: skip
    assert '"value": "disable"' in out


def test_6_reset_brings_every_switch_back_to_the_baseline():
    # Tests 3 to 5 leave web, app and tenant-a in place; reset must remove all three.
    assert set(sot.load(REPO).services) == {"web", "app", "tenant-a"}
    result = vca_lab.reset(REPO)
    # leaf1: mac-web, mac-app, ipvrf-tenant-a, 3 vxlan-interfaces, irb0, 2 host ports. leaf2 and
    # leaf3: 2 instances, 2 vxlan-interfaces, irb0, 1 host port. The spines were undrained.
    assert result == {"spine1": 0, "spine2": 0, "leaf1": 9, "leaf2": 6, "leaf3": 6}
    assert sot.load(REPO).services == {}
    assert config("leaf1", "/network-instance[name=mac-web]") == []
    assert config("leaf1", "/interface[name=irb0]") == []  # deleting tenant-a leaves an empty irb0
    assert set(vca_lab.reset(REPO).values()) == {0}, "a second reset must find the baseline"
    phase2 = subprocess.run(  # noqa: S603
        ["uv", "run", "pytest", "-m", "lab", "-q", "tests/lab/test_p2_fabric.py"],  # noqa: S607
        cwd=REPO, capture_output=True, text=True, timeout=900,
    )  # fmt: skip
    assert phase2.returncode == 0, phase2.stdout[-2000:]
