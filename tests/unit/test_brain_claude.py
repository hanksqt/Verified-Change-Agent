"""The Claude brain against a fake Anthropic client that answers with real SDK Message objects."""

import asyncio
import json
import logging
from pathlib import Path

import anthropic
import httpx2
import pytest
import yaml
from anthropic.types import Message

from vca.agents.brains import BrainRefused, claude
from vca.mcp_servers import catalog

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
WEB = yaml.safe_load((REPO / "tests/fixtures/intents/web-create.yaml").read_text())
KEY = "sk-ant-test-" + "k" * 40
READ = [{"name": t.name, "description": f"{t.title}.", "input_schema": {"type": "object"}}
        for t in catalog.tools_of("fabric-ro") if t.read_only]  # fmt: skip


def message(*content, stop="tool_use", tokens=(120, 30)):
    return Message.model_validate({
        "id": "msg_01", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
        "content": list(content), "stop_reason": stop, "stop_sequence": None,
        "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1]}})  # fmt: skip


def use(name, data, n=1):
    return {"type": "tool_use", "id": f"toolu_0{n}", "name": name, "input": data}


class Fake:
    """Stands in for AsyncAnthropic: hands back the given replies in order, records each request."""

    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []
        self.messages = self

    async def create(self, **request):
        self.requests.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def brain(tmp_path, fake, calls=None):
    async def call(name, args):
        calls.append((name, args)) if calls is not None else None
        return {"services": [], "devices": ["leaf1", "leaf2"]}

    return claude.ClaudeBrain(tmp_path, READ, call, client=fake)


def run(coro):
    return asyncio.run(coro)


def test_the_model_gets_only_read_only_fabric_tools_and_submit_intent(tmp_path):
    fake = Fake(message(use("submit_intent", {"intent": WEB})))
    assert run(brain(tmp_path, fake).intent("connect the web servers")) == WEB
    names = {t["name"] for t in fake.requests[0]["tools"]}
    assert names == {"list_devices", "list_services", "get_state", "bgp_summary",
                     "evpn_service_status", "diff_changeset", "pending_commits",
                     "find_drift", "submit_intent"}  # fmt: skip
    assert not {"plan_change", "apply_change", "confirm_change", "cancel_change", "extend_change",
                "snapshot", "ping"} & names  # fmt: skip


def test_the_model_is_never_offered_the_change_agents_bookkeeping_fields(tmp_path):
    fake = Fake(message(use("submit_intent", {"intent": WEB})))
    run(brain(tmp_path, fake).intent("connect the web servers"))
    (submit,) = [t for t in fake.requests[0]["tools"] if t["name"] == "submit_intent"]
    variants = submit["input_schema"]["$defs"]
    assert {"L2Segment", "L3Tenant", "SpineDrain"} <= set(variants)
    for name, variant in variants.items():
        offered = set(variant.get("properties", {})) | set(variant.get("required", []))
        assert not {"change_id", "requested_by", "reason"} & offered, name
    assert "vlan" in variants["L2Segment"]["properties"]


def test_bookkeeping_the_model_sends_anyway_is_dropped(tmp_path):
    sent = WEB | {"reason": "Connect the web servers", "requested_by": "x"}
    fake = Fake(message(use("submit_intent", {"intent": sent})))
    assert run(brain(tmp_path, fake).intent("connect the web servers")) == WEB


@pytest.mark.parametrize("name", ["apply_change", "snapshot", "plan_change", "ping"])
def test_a_tool_that_is_not_read_only_is_never_given_to_the_model(tmp_path, name):
    tool = {"name": name, "description": "x", "input_schema": {"type": "object"}}
    with pytest.raises(ValueError, match=f"{name} is not a read-only fabric tool"):
        claude.ClaudeBrain(tmp_path, [*READ, tool], None, client=Fake())


def test_lookups_are_answered_and_the_last_round_forces_submit_intent(tmp_path):
    calls = []
    fake = Fake(message(use("list_services", {})), message(use("list_devices", {}, 2)),
                message(use("get_state", {"device": "leaf1", "path": "interfaces"}, 3)),
                message(use("submit_intent", {"intent": WEB}, 4)))  # fmt: skip
    assert run(brain(tmp_path, fake, calls).intent("connect the web servers")) == WEB
    assert [r["tool_choice"] for r in fake.requests] == [{"type": "any"}] * 3 + [
        {"type": "tool", "name": "submit_intent"}]  # fmt: skip
    assert calls == [("list_services", {}), ("list_devices", {}),
                     ("get_state", {"device": "leaf1", "path": "interfaces"})]  # fmt: skip
    last = fake.requests[3]["messages"]
    assert last[-1]["content"][0]["tool_use_id"] == "toolu_03"
    assert json.loads(last[-1]["content"][0]["content"])["devices"] == ["leaf1", "leaf2"]


def test_every_request_is_haiku_5_5_and_sends_no_sampling_parameters(tmp_path):
    """Section 3.15 says temperature 0; Haiku 5.5 answers any non-default value with a 400."""
    fake = Fake(message(use("submit_intent", {"intent": WEB})))
    run(brain(tmp_path, fake).intent("connect the web servers"))
    assert fake.requests[0]["model"] == "claude-haiku-5-5"
    assert not {"temperature", "top_p", "top_k"} & set(fake.requests[0])


def test_a_tool_the_model_was_not_given_is_answered_with_an_error_and_never_run(tmp_path):
    calls = []
    fake = Fake(message(use("apply_change", {"change_id": "x"})),
                message(use("submit_intent", {"intent": WEB}, 2)))  # fmt: skip
    assert run(brain(tmp_path, fake, calls).intent("apply it")) == WEB
    result = fake.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] is True and "not one of your tools" in result["content"]
    assert calls == []


@pytest.mark.parametrize(
    ("reply", "reason"),
    [(message({"type": "text", "text": "Which VLAN?"}, stop="end_turn"), "no intent"),
     (message({"type": "text", "text": ""}, stop="refusal"), "declined"),
     (message(use("submit_intent", {"intent": "web"})), "no intent")],
)  # fmt: skip
def test_a_reply_without_an_intent_is_refused(tmp_path, reply, reason):
    with pytest.raises(BrainRefused, match=reason):
        run(brain(tmp_path, Fake(reply)).intent("something"))


def test_each_request_adds_its_token_usage_to_run_usage_jsonl(tmp_path):
    fake = Fake(message(use("list_services", {}), tokens=(200, 40)),
                message(use("submit_intent", {"intent": WEB}, 2), tokens=(260, 55)))  # fmt: skip
    run(brain(tmp_path, fake).intent("connect the web servers"))
    lines = [json.loads(x) for x in (tmp_path / "run/usage.jsonl").read_text().splitlines()]
    assert [(u["purpose"], u["round"], u["input_tokens"], u["output_tokens"]) for u in lines] == [
        ("intent", 1, 200, 40), ("intent", 2, 260, 55)]  # fmt: skip
    assert {u["model"] for u in lines} == {"claude-haiku-5-5"}


def test_an_api_failure_is_refused_without_the_key_in_the_text_or_the_log(tmp_path, caplog):
    request = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    error = anthropic.AuthenticationError(
        "invalid x-api-key", response=httpx2.Response(401, request=request), body=None
    )
    caplog.set_level(logging.DEBUG)
    (tmp_path / ".secrets").mkdir()
    (tmp_path / ".secrets/anthropic_api_key").write_text(KEY + "\n")
    made = claude.ClaudeBrain.from_root(tmp_path, READ, None)
    made.client = Fake(error)
    with pytest.raises(BrainRefused, match="the Claude API refused the request: 401") as e:
        run(made.intent("connect the web servers"))
    assert KEY not in str(e.value) and KEY not in caplog.text and KEY not in repr(made)


@pytest.mark.parametrize("text", [None, "", "\n"])
def test_without_a_key_the_brain_says_where_it_goes(tmp_path, text):
    if text is not None:
        (tmp_path / ".secrets").mkdir()
        (tmp_path / ".secrets/anthropic_api_key").write_text(text)
    with pytest.raises(
        BrainRefused, match=r"put an Anthropic API key in \.secrets/anthropic_api_key"
    ):
        claude.ClaudeBrain.from_root(tmp_path, READ, None)


def test_the_summary_is_the_models_words_with_the_real_devices_and_hash(tmp_path):
    fake = Fake(message({"type": "text", "text": "Adds VLAN 100 for the web servers."},
                        stop="end_turn"))  # fmt: skip
    plan = {"plan_hash": "3f2a9c1b7d04" + "0" * 52, "devices": ["leaf1", "leaf2"], "diffs": {}}
    text = run(brain(tmp_path, fake).summary(WEB, plan))
    assert text == ("Adds VLAN 100 for the web servers. Changes leaf1 and leaf2. "
                    "Plan hash 3f2a9c1b7d04.")  # fmt: skip
    assert "tools" not in fake.requests[0]


def test_control_characters_in_the_models_words_never_reach_the_terminal(tmp_path):
    # Tool results can carry text someone typed on a switch; the summary is printed by vca.
    said = "Adds \x1b]0;owned\x07VLAN 100\x1b[2J for\tthe web\x00 servers."
    fake = Fake(message({"type": "text", "text": said}, stop="end_turn"))
    plan = {"plan_hash": "3f2a9c1b7d04" + "0" * 52, "devices": ["leaf1"], "diffs": {}}
    text = run(brain(tmp_path, fake).summary(WEB, plan))
    assert (
        text
        == "Adds ]0;ownedVLAN 100[2J for the web servers. Changes leaf1. Plan hash 3f2a9c1b7d04."
    )


def test_when_the_summary_call_fails_the_plain_description_is_used(tmp_path):
    fake = Fake(anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x")))
    plan = {"plan_hash": "3f2a9c1b7d04" + "0" * 52, "devices": ["leaf1", "leaf2"], "diffs": {}}
    text = run(brain(tmp_path, fake).summary(WEB, plan))
    assert text.startswith("Create segment web (VLAN 100) on leaf1 ethernet-1/1")
    assert text.endswith("Changes leaf1 and leaf2. Plan hash 3f2a9c1b7d04.")


POSTCHECK = {
    "verdict": "FAIL",
    "checks": [{"id": "C3", "status": "fail", "summary": "no IMET route"}],
}
FAILED = {"postcheck": POSTCHECK, "reason": "post-check failed"}


def test_the_explanation_is_the_models_words(tmp_path):
    fake = Fake(
        message({"type": "text", "text": "leaf2 never learned the route."}, stop="end_turn")
    )
    assert run(brain(tmp_path, fake).explain(FAILED)) == "leaf2 never learned the route."
    assert "no IMET route" in fake.requests[0]["messages"][0]["content"]


def test_when_the_explanation_call_fails_the_failed_checks_are_listed(tmp_path):
    fake = Fake(anthropic.APIConnectionError(request=httpx2.Request("POST", "https://x")))
    text = run(brain(tmp_path, fake).explain(FAILED))
    assert text == "Rolled back because the post-check failed: C3 no IMET route."
