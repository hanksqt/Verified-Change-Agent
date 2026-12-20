"""The Claude brain (Section 3.15): claude-haiku-5-5 turns a sentence into an intent.

The model may look things up with read-only fabric-ro tools for three rounds (tool_choice any),
and the fourth round forces submit_intent. Section 3.15 asks for temperature 0, but claude-haiku-5-5
answers any non-default sampling value with a 400 (and the SDK's API version, 2026-10-21, refuses
all of them), so none is sent; the forced tool and its schema keep the answer to one shape.
The API key is read from .secrets/anthropic_api_key and only ever handed to the SDK client.
"""

import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import anthropic

from vca import intent as intents
from vca.agents.brains import BrainRefused, describe, facts, failed_checks, plain_explanation
from vca.device.lock import _now
from vca.mcp_servers import catalog

log = logging.getLogger(__name__)

MODEL = "claude-haiku-5-5"
ROUNDS = 4
MAX_TOKENS = 4096
TIMEOUT = 60.0
RESULT_LIMIT = 20_000  # characters of one tool answer the model sees
WORDS_LIMIT = 600
READ_ONLY = frozenset(t.name for t in catalog.tools_of("fabric-ro") if t.read_only)
Call = Callable[[str, dict], Awaitable[dict]]

SYSTEM = """You turn an operator's request for a small EVPN-VXLAN lab fabric into exactly one \
intent and submit it with the submit_intent tool. The other tools only read the fabric: use \
them to find device names, ports and existing services when the request does not name them. \
Never invent a \
device, port, VLAN or address that neither the request nor the fabric gives you. Whatever you \
submit is checked against the fabric and must be approved by the operator before it is applied."""
SUMMARY = """In one or two plain sentences for a network operator, say what this change does to \
the fabric. Name the service and the devices. No preamble."""
EXPLAIN = """In one or two plain sentences for a network operator, say why this change was rolled \
back, from the failed checks given. No preamble."""


# The change agent fills these itself; the request text is already in the change record.
BOOKKEEPING = frozenset({"change_id", "requested_by", "reason"})


def _offered(variant: dict) -> dict:
    """One intent type's schema without the bookkeeping fields."""
    found = dict(variant)
    if "properties" in found:
        found["properties"] = {k: v for k, v in found["properties"].items() if k not in BOOKKEEPING}
    if "required" in found:
        found["required"] = [k for k in found["required"] if k not in BOOKKEEPING]
    return found


def _submit_tool() -> dict:
    schema = intents.json_schema()  # a oneOf at the top; a tool's input must be an object
    return {
        "name": "submit_intent",
        "description": "Submit the one intent for this request.",
        "input_schema": {
            "type": "object",
            "properties": {
                "intent": {"oneOf": schema["oneOf"], "discriminator": schema["discriminator"]}
            },
            "required": ["intent"],
            "additionalProperties": False,
            "$defs": {name: _offered(variant) for name, variant in schema["$defs"].items()},
        },
    }


def printable(text: str) -> str:
    """Whitespace becomes a space and other control characters go: vca prints these words, and
    tool results can carry text someone typed on a switch (an escape sequence, say)."""
    return "".join(c if c.isprintable() else " " if c.isspace() else "" for c in text)


class ClaudeBrain:
    name = "claude"

    def __init__(self, root: Path, tools: list[dict], call: Call | None, client=None):
        """`tools` are fabric-ro tool definitions; any not read-only in the catalog is refused."""
        for tool in tools:
            if tool["name"] not in READ_ONLY:
                raise ValueError(f"{tool['name']} is not a read-only fabric tool")
        self.root = Path(root)
        self.read = {t["name"] for t in tools}
        self.tools = [*tools, _submit_tool()]
        self.call = call
        self.client = client

    @classmethod
    def from_root(cls, root: Path, tools: list[dict], call: Call | None) -> ClaudeBrain:
        try:
            key = (Path(root) / ".secrets" / "anthropic_api_key").read_text().strip()
        except FileNotFoundError:
            key = ""
        if not key:
            raise BrainRefused("the Claude brain is off: put an Anthropic API key in "
                               ".secrets/anthropic_api_key")  # fmt: skip
        return cls(root, tools, call, client=anthropic.AsyncAnthropic(api_key=key, timeout=TIMEOUT))

    async def _ask(self, purpose: str, round_: int, **request):
        try:
            response = await self.client.messages.create(
                model=MODEL, max_tokens=MAX_TOKENS, **request
            )
        except anthropic.APIStatusError as e:
            raise BrainRefused(f"the Claude API refused the request: {e.status_code}") from None
        except anthropic.APIConnectionError:
            raise BrainRefused("the Claude API could not be reached") from None
        self._usage(purpose, round_, response.usage)
        if response.stop_reason == "refusal":
            raise BrainRefused("the model declined this request")
        return response

    def _usage(self, purpose: str, round_: int, usage) -> None:
        line = {"time": _now(), "model": MODEL, "purpose": purpose, "round": round_,
                "input_tokens": usage.input_tokens, "output_tokens": usage.output_tokens,
                "cache_read_input_tokens": usage.cache_read_input_tokens or 0,
                "cache_creation_input_tokens": usage.cache_creation_input_tokens or 0}  # fmt: skip
        path = self.root / "run" / "usage.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(line, sort_keys=True) + "\n")

    async def intent(self, text: str) -> dict:
        messages = [{"role": "user", "content": text}]
        for round_ in range(1, ROUNDS + 1):
            forced = (
                {"type": "tool", "name": "submit_intent"} if round_ == ROUNDS else {"type": "any"}
            )
            response = await self._ask("intent", round_, system=SYSTEM, tools=self.tools,
                                       tool_choice=forced, messages=messages)  # fmt: skip
            uses = [b for b in response.content if b.type == "tool_use"]
            submitted = next((b for b in uses if b.name == "submit_intent"), None)
            if submitted is not None:
                found = submitted.input.get("intent") if isinstance(submitted.input, dict) else None
                if not isinstance(found, dict):
                    raise BrainRefused("the model gave no intent")
                return {k: v for k, v in found.items() if k not in BOOKKEEPING}
            if not uses:
                raise BrainRefused("the model gave no intent")
            messages.append({"role": "assistant", "content": response.content})
            messages.append({"role": "user", "content": [await self._run(b) for b in uses]})
        raise BrainRefused(f"the model gave no intent in {ROUNDS} rounds")

    async def _run(self, block) -> dict:
        result = {"type": "tool_result", "tool_use_id": block.id}
        if block.name not in self.read:
            return result | {"content": f"{block.name} is not one of your tools", "is_error": True}
        try:
            answer = await self.call(block.name, dict(block.input))
        except Exception as e:  # the model sees the failure and can look elsewhere
            log.warning("lookup %s failed: %s", block.name, e)
            return result | {"content": str(e)[:300], "is_error": True}
        return result | {"content": json.dumps(answer, sort_keys=True, default=str)[:RESULT_LIMIT]}

    async def _words(self, purpose: str, system: str, content: str) -> str:
        """The model's text, or "" when it cannot answer: the caller falls back to plain words."""
        try:
            response = await self._ask(purpose, 1, system=system,
                                       messages=[{"role": "user", "content": content}])  # fmt: skip
        except BrainRefused as e:
            log.warning("the %s fell back to plain words: %s", purpose, e)
            return ""
        said = " ".join(b.text for b in response.content if b.type == "text")
        return printable(said).strip()[:WORDS_LIMIT]

    async def summary(self, intent: dict, plan: dict) -> str:
        content = json.dumps({"intent": intent, "device_diffs": plan.get("diffs", {})},
                             sort_keys=True)[:RESULT_LIMIT]  # fmt: skip
        words = await self._words("summary", SUMMARY, content)
        return f"{words or describe(intent)} {facts(plan)}"

    async def explain(self, record: dict) -> str:
        content = json.dumps(
            {"failed_checks": failed_checks(record), "reason": record.get("reason")}
        )
        return await self._words("explanation", EXPLAIN, content) or plain_explanation(record)
