"""How the verifier reaches the fabric: fabric-ro and probe over MCP with its own tokens
(vca.agents.mcp_client), wrapped in the Reader and Prober the Phase 6 checks take."""

from collections.abc import Callable

from vca.agents.mcp_client import McpError, ToolRefused
from vca.checks.probe import PingResult, ProbeError
from vca.device.gnmi import Snapshot
from vca.device.values import Entry

CLIENT_ID = "verifier"

Call = Callable[[str, str, dict], dict]  # (server, tool, arguments) -> structured content


class McpReader:
    """The checks' Reader over fabric-ro `get_state`: only catalog patterns, read as vca-ro."""

    def __init__(self, call: Call):
        self.call = call

    def read(self, node: str, name: str) -> list[Entry]:
        got = self.call("fabric-ro", "get_state", {"device": node, "path": name})
        return [Entry(keys=e["keys"], value=e["value"]) for e in got["entries"]]

    def config(self, node: str, paths: list[str]) -> Snapshot:
        raise McpError("fabric-ro has no raw config read; C1 comes from diff_changeset")


class McpProber:
    """The checks' Prober over probe `ping`. A refused ping is a ProbeError, as in checks/probe."""

    def __init__(self, call: Call):
        self.call = call

    def ping(self, host: str, target: str) -> PingResult:
        return self._ping(host, target, large=False)

    def ping_large(self, host: str, target: str) -> PingResult:
        return self._ping(host, target, large=True)

    def _ping(self, host: str, target: str, large: bool) -> PingResult:
        try:
            got = self.call("probe", "ping", {"host": host, "target": target, "large": large})
        except ToolRefused as e:
            raise ProbeError(str(e)) from None
        return PingResult(host=host, target=target, sent=got["sent"], received=got["received"])
