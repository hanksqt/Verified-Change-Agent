"""The Phase 9 flow on the simulator with the scripted brain, through the `vca` commands: show the
plan, reject, a wrong hash, expiry after the corpus timeout, approve with the shown hash and ping.
Approvals use the hash the agent printed; nothing here signs a token itself."""

import asyncio
import re
import time
from pathlib import Path

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.types import GetTaskRequest, TaskState
from typer.testing import CliRunner

from vca import sot
from vca.agents.change import records
from vca.agents.change.statemachine import State
from vca.cli import vca, vca_dev
from vca.device import tx
from vca.device.values import entries

pytestmark = pytest.mark.usefixtures("fabric")

WEB = "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"
TIMEOUT = 10  # conftest APPROVAL_TIMEOUT
H2 = "10.100.0.12"  # sot/fabric.yaml, link L8
SWITCHES = ["spine1", "spine2", "leaf1", "leaf2", "leaf3"]
FOUND: dict = {}


def run(*args: str):
    result = CliRunner().invoke(vca.app, list(args))
    return result.exit_code, result.output


def planned(text: str = WEB) -> tuple[str, str]:
    """`vca change` up to the approval question; returns the change id and the shown hash."""
    code, output = run("change", text)
    assert code == 0, output
    shown = re.search(r"vca approve (\S+) (\S+)", output)
    assert shown, output
    assert records.load(Path.cwd(), shown[1]).state == State.AWAITING_APPROVAL
    return shown[1], shown[2]


def commits() -> dict[str, list]:
    found = {}
    for node in SWITCHES:
        with tx.GnmiDevice(vca_dev.gnmi_client(Path.cwd(), node, "vca-ro")) as device:
            found[node] = [e.keys for e in entries(device.client.get([tx.COMMITS]), tx.COMMITS)]
    return found


def task_state(task_id: str) -> int:
    async def get():
        async with httpx.AsyncClient(timeout=30) as http:
            client = await create_client(vca.CHANGE_AGENT_URL, ClientConfig(httpx_client=http))
            try:
                return (await client.get_task(GetTaskRequest(id=task_id))).status.state
            finally:
                await client.close()

    return asyncio.run(get())


def test_1_a_rejected_change_ends_rejected_and_no_switch_has_a_new_commit():
    before = commits()
    change_id, _ = planned()
    code, output = run("reject", change_id)
    assert code == 0, output
    assert records.load(Path.cwd(), change_id).state == State.REJECTED
    assert commits() == before
    assert sot.load(Path.cwd()).services == {}


def test_2_a_wrong_hash_is_refused_and_the_task_stays_input_required():
    change_id, shown = planned()
    wrong = "0" * 12 if shown != "0" * 12 else "f" * 12
    code, output = run("approve", change_id, wrong)
    assert code == 1 and "does not match" in output
    record = records.load(Path.cwd(), change_id)
    assert record.state == State.AWAITING_APPROVAL
    assert task_state(record.task_id) == TaskState.TASK_STATE_INPUT_REQUIRED
    FOUND["waiting"] = change_id


def test_3_with_no_answer_the_change_expires_after_the_corpus_timeout():
    change_id = FOUND["waiting"]
    deadline = time.monotonic() + TIMEOUT + 20
    while (record := records.load(Path.cwd(), change_id)).state == State.AWAITING_APPROVAL:
        assert time.monotonic() < deadline, "the change did not expire"
        time.sleep(0.5)
    assert record.state == State.EXPIRED and record.reason == f"no answer in {TIMEOUT} s"
    assert task_state(record.task_id) == TaskState.TASK_STATE_CANCELED
    code, output = run("approve", change_id, record.plan_hash[:12])
    assert code == 1 and "is EXPIRED" in output


def test_4_approving_with_the_shown_hash_confirms_and_h1_pings_h2():
    assert not vca_dev.ping(Path.cwd(), "h1", H2), "h1 reaches h2 before the change"
    change_id, shown = planned()
    code, output = run("approve", change_id, shown)
    assert code == 0, output
    record = records.load(Path.cwd(), change_id)
    assert record.state == State.CONFIRMED, record.reason
    assert record.postcheck["verdict"] == "PASS" and record.trace_id
    assert set(sot.load(Path.cwd()).services) == {"web"}
    assert vca_dev.ping(Path.cwd(), "h1", H2, attempts=5)
