"""The scripted brain: the fixed grammar of Appendix A.3, for CI, the corpus and demos.

Matching is on the lower-cased text with runs of whitespace made single spaces, and a sentence
must match one form whole; anything else is refused with the one documented message.
"""

import re
from pathlib import Path

from vca import sot
from vca.agents.brains import BrainRefused, describe, facts, plain_explanation
from vca.intent import L2Segment, L3Tenant

REFUSED = "I can only parse the documented commands"
_FORMS = {
    "segment": re.compile(r"create segment (\S+) vlan (\d+) on (\S+ \S+(?: and \S+ \S+)*)"),
    "delete_segment": re.compile(r"delete segment (\S+)"),
    "tenant": re.compile(
        r"create tenant (\S+) l3vni (\d+) over (\S+(?: and \S+)*)"
        r" gateways ([^\s=]+=\S+(?: [^\s=]+=\S+)*)"
    ),
    "delete_tenant": re.compile(r"delete tenant (\S+)"),
    "attach": re.compile(r"attach (\S+) (\S+) to segment (\S+)"),
    "detach": re.compile(r"detach (\S+) (\S+) from segment (\S+)"),
    "drain": re.compile(r"drain (\S+)"),
    "undrain": re.compile(r"undrain (\S+)"),
}
_STORED = {"exclude": {"change_id", "requested_by", "reason"}, "mode": "json"}


class ScriptedBrain:
    name = "scripted"

    def __init__(self, root: Path):
        self.root = Path(root)

    async def intent(self, text: str) -> dict:
        line = " ".join(text.lower().split())
        for form, pattern in _FORMS.items():
            if match := pattern.fullmatch(line):
                return self._build(form, *match.groups())
        raise BrainRefused(REFUSED)

    def _build(self, form: str, *g: str) -> dict:
        if form == "segment":
            members = [dict(zip(("device", "port"), m.split(" "), strict=True))
                       for m in g[2].split(" and ")]  # fmt: skip
            return {"type": "l2_segment", "action": "create", "name": g[0], "vlan": int(g[1]),
                    "members": members}  # fmt: skip
        if form == "tenant":
            pairs = [p.split("=", 1) for p in g[3].split(" ")]
            gateways = dict(pairs)
            if len(gateways) != len(pairs):
                raise BrainRefused("a segment has more than one gateway")
            return {"type": "l3_tenant", "action": "create", "name": g[0], "l3_vni": int(g[1]),
                    "segments": g[2].split(" and "), "gateways": gateways}  # fmt: skip
        if form in ("delete_segment", "delete_tenant"):
            kind, model = (
                ("segment", L2Segment) if form == "delete_segment" else ("tenant", L3Tenant)
            )
            service = sot.load(self.root).services.get(g[0])
            if not isinstance(service, model):
                raise BrainRefused(f"{kind} {g[0]} is not in the source of truth")
            return service.model_dump(**_STORED) | {"action": "delete"}
        if form in ("attach", "detach"):
            return {"type": f"port_{form}", "segment": g[2], "device": g[0], "port": g[1]}
        return {"type": f"spine_{form}", "spine": g[0]}

    async def summary(self, intent: dict, plan: dict) -> str:
        return f"{describe(intent)} {facts(plan)}"

    async def explain(self, record: dict) -> str:
        return plain_explanation(record)
