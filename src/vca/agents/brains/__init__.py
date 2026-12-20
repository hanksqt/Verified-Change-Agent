"""Brains (Section 3.15) turn an operator's sentence into an intent and write the words around a
change. They never get a write tool: whatever they return goes through P1 to P5 like any intent."""

from typing import Protocol


class BrainRefused(ValueError):
    """The text could not be turned into an intent; the message says why, for the operator."""


class Brain(Protocol):
    name: str

    async def intent(self, text: str) -> dict:
        """The intent for `text`, not yet validated; raises BrainRefused."""

    async def summary(self, intent: dict, plan: dict) -> str:
        """The plain-English plan shown at approval. `plan` is fabric-rw's plan_change answer."""

    async def explain(self, record: dict) -> str:
        """A short explanation of a rollback, from the change record."""


def joined(items: list[str]) -> str:
    """a, a and b, a, b and c."""
    return " and ".join([", ".join(items[:-1]), items[-1]] if len(items) > 2 else items)


def describe(intent: dict) -> str:
    """One sentence on what an intent does, for summaries."""
    kind = intent.get("type")
    if kind == "l2_segment":
        ports = joined([f"{m['device']} {m['port']}" for m in intent["members"]])
        where = "on" if intent["action"] == "create" else "from"
        what = f"{intent['action'].capitalize()} segment {intent['name']} (VLAN {intent['vlan']})"
        return f"{what} {where} {ports}."
    if kind == "l3_tenant":
        gateways = " ".join(f"{s}={g}" for s, g in intent["gateways"].items())
        what = f"{intent['action'].capitalize()} tenant {intent['name']}"
        return (f"{what} (L3 VNI {intent['l3_vni']}) over {joined(intent['segments'])}, "
                f"gateways {gateways}.")  # fmt: skip
    if kind == "port_attach":
        return f"Attach {intent['device']} {intent['port']} to segment {intent['segment']}."
    if kind == "port_detach":
        return f"Detach {intent['device']} {intent['port']} from segment {intent['segment']}."
    if kind in ("spine_drain", "spine_undrain"):
        return f"{kind.removeprefix('spine_').capitalize()} {intent['spine']}."
    if kind == "l3_out":
        peer = f"{intent['peer_ip']} (AS {intent['peer_as']})"
        return (
            f"Connect tenant {intent['tenant']} to {peer} on {intent['device']} {intent['port']}."
        )
    return f"A {kind} change."


def facts(plan: dict) -> str:
    """The part of every summary that code writes, never a model: the devices and the hash."""
    return f"Changes {joined(plan['devices']) or 'no device'}. Plan hash {plan['plan_hash'][:12]}."


def failed_checks(record: dict) -> list[str]:
    checks = (record.get("postcheck") or {}).get("checks", [])
    return [f"{c['id']} {c['summary']}" for c in checks if c.get("status") == "fail"]


def plain_explanation(record: dict) -> str:
    if failed := failed_checks(record):
        return f"Rolled back because the post-check failed: {'; '.join(failed)}."
    return f"Rolled back: {record.get('reason') or 'no reason recorded'}."
