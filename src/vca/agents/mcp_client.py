"""The agents' MCP client side: one HTTP client per server with the agent's own bearer token, and
`Fabric`, the open sessions of one request.

Sync code (the Phase 6 checks) runs in a worker thread and reaches the sessions through
`Fabric.call`, which hands each call to the request's event loop; async code awaits `acall`.
"""

import asyncio
from contextlib import AsyncExitStack
from pathlib import Path

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from vca.device.gnmi import DeviceError
from vca.mcp_servers import auth

TIMEOUT = 30.0  # MCP call timeout in clients (Section 3.16)
REASON_LIMIT = 300


class McpError(DeviceError):
    """A fabric-ro or probe call that did not answer; a check turns it into a FAIL with the text."""


class ToolRefused(McpError):
    """The tool answered with an error result (isError), such as a host off the allow-list."""


def http_client(url: str, token: str, headers: dict[str, str], timeout: float = TIMEOUT) -> Client:
    http = httpx2.AsyncClient(headers={**headers, "Authorization": f"Bearer {token}"},
                              timeout=timeout)  # fmt: skip
    return Client(streamable_http_client(url, http_client=http), read_timeout_seconds=timeout)


def clients(
    root: Path,
    client_id: str,
    servers: list[str],
    headers: dict[str, str],
    urls: dict[str, str] | None = None,
    timeout: float = TIMEOUT,
) -> dict[str, Client]:
    """An HTTP client per server with `client_id`'s own token and the trace headers. `urls`
    replaces the 3.12 addresses (tests run fakes on free ports)."""
    try:
        tokens = auth.load_tokens(root / ".secrets" / "mcp_tokens.json")
    except auth.AuthError as e:  # its text names the file and the fix, never a token
        raise McpError(str(e)) from None
    mine = {t.server: t.token for t in tokens if t.client_id == client_id}
    missing = [s for s in servers if s not in mine]
    if missing:
        raise McpError(f"no {client_id} token for {', '.join(missing)}: run make secrets")
    return {s: http_client((urls or {}).get(s) or auth.url(s), mine[s], headers, timeout)
            for s in servers}  # fmt: skip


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

    async def tools(self, server: str) -> list:
        """The server's tools/list, each with its name, description and input schema."""
        try:
            return (await self.sessions[server].list_tools()).tools
        except Exception as e:
            raise McpError(f"{server} tools/list: {type(e).__name__}") from None

    def call(self, server: str, tool: str, arguments: dict) -> dict:
        future = asyncio.run_coroutine_threadsafe(self.acall(server, tool, arguments), self.loop)
        try:
            return future.result(self.timeout)
        except TimeoutError:
            future.cancel()
            raise McpError(f"{server} {tool}: no answer in {self.timeout:g} s") from None
