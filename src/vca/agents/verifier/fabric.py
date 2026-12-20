"""How the verifier reaches the fabric: fabric-ro and probe over MCP with its own tokens, wrapped in
the Reader and Prober the Phase 6 checks take.

The checks are sync code and run in a worker thread; the MCP sessions live on the request's event
loop. `Fabric.call` hands each call to that loop and waits, so one session per server serves the
whole request.
"""

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from vca.checks.probe import PingResult, ProbeError
from vca.device.gnmi import DeviceError, Snapshot
from vca.device.values import Entry
from vca.mcp_servers import auth

CLIENT_ID = "verifier"
TIMEOUT = 30.0  # MCP call timeout in clients (Section 3.16)
REASON_LIMIT = 300

Call = Callable[[str, str, dict], dict]  # (server, tool, arguments) -> structured content


class McpError(DeviceError):
    """A fabric-ro or probe call that did not answer; a check turns it into a FAIL with the text."""


class ToolRefused(McpError):
    """The tool answered with an error result (isError), such as a host off the allow-list."""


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


def http_client(url: str, token: str, headers: dict[str, str], timeout: float = TIMEOUT) -> Client:
    http = httpx2.AsyncClient(headers={**headers, "Authorization": f"Bearer {token}"},
                              timeout=timeout)  # fmt: skip
    return Client(streamable_http_client(url, http_client=http), read_timeout_seconds=timeout)


def clients(
    root: Path, servers: list[str], headers: dict[str, str], urls: dict[str, str] | None = None
) -> dict[str, Client]:
    """An HTTP client per server with the verifier's own token and the trace headers. `urls`
    replaces the 3.12 addresses (tests run fakes on free ports)."""
    try:
        tokens = auth.load_tokens(root / ".secrets" / "mcp_tokens.json")
    except auth.AuthError as e:  # its text names the file and the fix, never a token
        raise McpError(str(e)) from None
    mine = {t.server: t.token for t in tokens if t.client_id == CLIENT_ID}
    missing = [s for s in servers if s not in mine]
    if missing:
        raise McpError(f"no {CLIENT_ID} token for {', '.join(missing)}: run make secrets")
    return {s: http_client((urls or {}).get(s) or auth.url(s), mine[s], headers) for s in servers}


class Fabric:
    """The MCP sessions of one request. Open it on the request's loop, then call from a thread."""

    def __init__(self, clients: dict[str, Client], timeout: float = TIMEOUT):
        self.clients, self.timeout = clients, timeout
        self.sessions: dict[str, Client] = {}

    async def __aenter__(self) -> Fabric:
        self.loop = asyncio.get_running_loop()
        self.stack = AsyncExitStack()
        for server, client in self.clients.items():
            try:
                self.sessions[server] = await self.stack.enter_async_context(client)
            except Exception as e:  # a server that is down: say which, never the token
                await self.stack.aclose()
                raise McpError(f"cannot reach {server}: {type(e).__name__}") from None
        return self

    async def __aexit__(self, *exc) -> None:
        await self.stack.aclose()

    async def acall(self, server: str, tool: str, arguments: dict) -> dict:
        try:
            result = await self.sessions[server].call_tool(tool, arguments)
        except Exception as e:  # transport or protocol failure mid-request
            raise McpError(f"{server} {tool}: {type(e).__name__}: {e}"[:REASON_LIMIT]) from None
        if result.is_error:
            text = result.content[0].text if result.content else "no reason given"
            raise ToolRefused(f"{server} {tool}: {text}"[:REASON_LIMIT])
        return result.structured_content or {}

    def call(self, server: str, tool: str, arguments: dict) -> dict:
        future = asyncio.run_coroutine_threadsafe(self.acall(server, tool, arguments), self.loop)
        try:
            return future.result(self.timeout)
        except TimeoutError:
            future.cancel()
            raise McpError(f"{server} {tool}: no answer in {self.timeout:g} s") from None
