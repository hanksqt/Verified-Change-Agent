"""Code the three MCP servers share: server setup, the token file, device clients, the path
allow-list and error mapping. It registers no tool (Section 3.12 rule 2).

Servers run from the repo root (`make services-up`), which holds sot/, run/ and .secrets/.
"""

import importlib.metadata
import json
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.applications import Starlette

from vca import sot
from vca.changeset import ChangeSet
from vca.checks.core import GnmiReader
from vca.cli import vca_dev
from vca.device.gnmi import DeviceError
from vca.device.jsonrpc import JsonRpcError
from vca.intent import check_change_id
from vca.mcp_servers import SERVERS
from vca.mcp_servers.auth import AuthError, StaticTokenVerifier, auth_settings, load_tokens
from vca.paths import PATHS, PathSpec

REASON_LIMIT = 200  # an error reason is a hint for the model, never a device dump


def root() -> Path:
    return Path.cwd()


class FileTokenVerifier(StaticTokenVerifier):
    """Reads `.secrets/mcp_tokens.json` on first use, so importing a server needs no secrets
    (CI lists its tools). `serve` loads it before listening, so a missing file stops startup."""

    def __init__(self):
        super().__init__([])
        self.loaded = False

    def load(self) -> None:
        self.entries = load_tokens(root() / ".secrets" / "mcp_tokens.json")
        self.loaded = True

    async def verify_token(self, token: str):
        if not self.loaded:
            try:
                self.load()
            except AuthError:
                return None  # every request is refused until the file exists
        return await super().verify_token(token)


def make_server(server: str, title: str, instructions: str) -> tuple[MCPServer, FileTokenVerifier]:
    verifier = FileTokenVerifier()
    built = MCPServer(
        name=f"vca-{server}",
        title=title,
        instructions=instructions,
        version=importlib.metadata.version("verified-change-agent"),
        token_verifier=verifier,
        auth=auth_settings(server),
    )
    return built, verifier


def transport_security() -> TransportSecuritySettings:
    """Only Host 127.0.0.1, with or without a port: anything else gets 421 (DNS rebinding)."""
    return TransportSecuritySettings(allowed_hosts=["127.0.0.1", "127.0.0.1:*"])


def app(server: MCPServer) -> Starlette:
    return server.streamable_http_app(transport_security=transport_security(), host="127.0.0.1")


def serve(server: MCPServer, verifier: FileTokenVerifier, name: str) -> None:
    verifier.load()
    uvicorn.run(app(server), host="127.0.0.1", port=SERVERS[name][0], log_level="info")


@contextmanager
def device_errors(what: str) -> Iterator[None]:
    """A device that fails becomes a tool error the model can read. Other exceptions are bugs and
    reach the client only as a generic error, so nothing else leaks."""
    try:
        yield
    except (DeviceError, JsonRpcError, OSError) as e:
        raise ToolError(f"{what}: {e}"[:REASON_LIMIT]) from None


def pattern(given: str) -> PathSpec:
    """A path from src/vca/paths.py, by name or exact pattern. Nothing else is ever read."""
    for spec in PATHS:
        if given in (spec.name, spec.pattern):
            return spec
    raise ToolError(f"{given[:60]!r} is not a path pattern in src/vca/paths.py")


def switch(base: Path, name: str) -> str:
    """The role of a fabric switch; hosts, wan1 and unknown names are refused."""
    roles = sot.switch_roles(sot.load(base).fabric)
    if name not in roles:
        raise ToolError(f"{name[:40]!r} is not a switch of the fabric")
    return roles[name]


def reader(user: str) -> GnmiReader:
    return GnmiReader(lambda node: vca_dev.gnmi_client(root(), node, user))


class Plan(BaseModel):
    """What `plan_change` stores in run/changes/<change_id>/plan.json and the other tools read."""

    model_config = ConfigDict(extra="forbid")

    change_id: str
    intent: dict
    ops: list[dict]
    plan_hash: str
    p1: dict
    p2: dict
    diffs: dict[str, str]

    def changeset(self) -> ChangeSet:
        return ChangeSet.of(self.ops)


def change_dir(base: Path, change_id: str) -> Path:
    """run/changes/<change_id>; only a canonical UUIDv7 names a folder."""
    try:
        check_change_id(change_id)
    except ValueError as e:
        raise ToolError(str(e)[:REASON_LIMIT]) from None
    return base / "run" / "changes" / change_id


def save_plan(base: Path, plan: Plan) -> Path:
    path = change_dir(base, plan.change_id) / "plan.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(plan.model_dump(mode="json"), indent=1, sort_keys=True) + "\n")
    tmp.replace(path)
    return path


def load_plan(base: Path, change_id: str) -> Plan:
    path = change_dir(base, change_id) / "plan.json"
    try:
        return Plan.model_validate_json(path.read_text())
    except FileNotFoundError:
        raise ToolError(f"no plan for change {change_id}") from None
    except ValidationError, ValueError:
        raise ToolError(f"the plan for change {change_id} is unreadable") from None
