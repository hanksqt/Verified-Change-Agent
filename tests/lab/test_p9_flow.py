"""Phase 9 check: the whole flow on the lab with the scripted brain, through the `vca` commands.

The module starts the services with a 10 s approval timeout (the corpus value), so the change
agent must not be running already. It starts from an empty sot/services/ and ends with vca-lab
reset. Approvals use the hash the agent printed; nothing here signs a token itself.
"""

import asyncio
import json
import os
import re
import time
from pathlib import Path

import httpx
import pytest
from a2a.client import ClientConfig, create_client
from a2a.types import GetTaskRequest, TaskState
from typer.testing import CliRunner

from vca import intent, sot
from vca.agents.change import records
from vca.agents.change.statemachine import State
from vca.cli import vca, vca_dev, vca_lab
from vca.device import tx
from vca.device.values import entries

pytestmark = pytest.mark.lab

REPO = Path(__file__).resolve().parents[2]
WEB = "create segment web vlan 100 on leaf1 ethernet-1/1 and leaf2 ethernet-1/1"
CLAUDE_WEB = "connect the web servers on leaf1 and leaf2 in vlan 100"
TIMEOUT = 10  # Section 3.16: the corpus approval timeout
H2 = "10.100.0.12"  # sot/fabric.yaml, link L8
SWITCHES = ["spine1", "spine2", "leaf1", "leaf2", "leaf3"]
FOUND: dict = {}


@pytest.fixture(scope="module", autouse=True)
def lab():
    assert sot.load(REPO).services == {}, "sot/services/ must be empty before this check"
    before = os.environ.get("VCA_APPROVAL_TIMEOUT")
    os.environ["VCA_APPROVAL_TIMEOUT"] = str(TIMEOUT)
    try:
        started = vca_lab.services_up(REPO)
    finally:
        if before is None:
            del os.environ["VCA_APPROVAL_TIMEOUT"]
        else:
            os.environ["VCA_APPROVAL_TIMEOUT"] = before
    if "change-agent" not in started:
        pytest.fail(
            "the change agent was already running: run make services-down, then this "
            "check, so it starts with the 10 s approval timeout"
        )
    yield
    vca_lab.services_down(REPO)
    vca_lab.reset(REPO)


def run(*args: str):
    result = CliRunner().invoke(vca.app, list(args))
    return result.exit_code, result.output


def planned(text: str = WEB, *options: str) -> tuple[str, str]:
    """`vca change` up to the approval question; returns the change id and the shown hash."""
    code, output = run("change", text, *options)
    assert code == 0, output
    shown = re.search(r"vca approve (\S+) (\S+)", output)
    assert shown, output
    assert records.load(REPO, shown[1]).state == State.AWAITING_APPROVAL
    return shown[1], shown[2]


def commits() -> dict[str, list]:
    """Every switch's commit history, as vca-ro reads it."""
    found = {}
    for node in SWITCHES:
        with tx.GnmiDevice(vca_dev.gnmi_client(REPO, node, "vca-ro")) as device:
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
    assert records.load(REPO, change_id).state == State.REJECTED
    assert commits() == before
    assert sot.load(REPO).services == {}


def test_2_a_wrong_hash_is_refused_and_the_task_stays_input_required():
    change_id, shown = planned()
    wrong = "0" * 12 if shown != "0" * 12 else "f" * 12
    code, output = run("approve", change_id, wrong)
    assert code == 1 and "does not match" in output
    record = records.load(REPO, change_id)
    assert record.state == State.AWAITING_APPROVAL
    assert task_state(record.task_id) == TaskState.TASK_STATE_INPUT_REQUIRED
    FOUND["waiting"] = change_id


def test_3_with_no_answer_the_change_expires_after_the_corpus_timeout():
    change_id = FOUND["waiting"]
    deadline = time.monotonic() + TIMEOUT + 20
    while (record := records.load(REPO, change_id)).state == State.AWAITING_APPROVAL:
        assert time.monotonic() < deadline, "the change did not expire"
        time.sleep(0.5)
    assert record.state == State.EXPIRED and record.reason == f"no answer in {TIMEOUT} s"
    assert task_state(record.task_id) == TaskState.TASK_STATE_CANCELED
    code, output = run("approve", change_id, record.plan_hash[:12])
    assert code == 1 and "is EXPIRED" in output


def test_4_approving_with_the_shown_hash_confirms_and_h1_pings_h2():
    assert not vca_dev.ping(REPO, "h1", H2), "h1 reaches h2 before the change"
    change_id, shown = planned()
    code, output = run("approve", change_id, shown)
    assert code == 0, output
    record = records.load(REPO, change_id)
    assert record.state == State.CONFIRMED, record.reason
    assert record.postcheck["verdict"] == "PASS" and record.trace_id
    assert set(sot.load(REPO).services) == {"web"}
    assert vca_dev.ping(REPO, "h1", H2, attempts=5)
    FOUND["web"] = record.intent


@pytest.mark.skipif(
    not (REPO / ".secrets/anthropic_api_key").is_file()
    or not (REPO / ".secrets/anthropic_api_key").read_text().strip(),
    reason="no key in .secrets/anthropic_api_key",
)
def test_5_the_claude_brain_reads_the_sentence_as_the_same_intent():
    usage = REPO / "run" / "usage.jsonl"
    lines = len(usage.read_text().splitlines()) if usage.is_file() else 0
    code, output = run("change", CLAUDE_WEB, "--brain", "claude")
    found = [r for r in records.all_records(REPO) if r.request == CLAUDE_WEB][-1]
    # Parsed, because the model fills a vni left out; web exists now, so P1 may reject it after.
    assert intent.parse_intent(found.intent) == intent.parse_intent(FOUND["web"]), output
    assert len(usage.read_text().splitlines()) > lines
    if found.state == State.AWAITING_APPROVAL:
        assert run("reject", found.change_id)[0] == 0
    assert json.loads(usage.read_text().splitlines()[-1])["model"] == "claude-haiku-5-5"
