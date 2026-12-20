"""Bearer tokens for the MCP servers, and the approval token for `apply_change` (3.12, 3.14).

A token names its server, and the verifier reports that server's URL as the token's resource, so
with `validate_token_resource=True` the SDK refuses a token issued for another server (401) and one
without the server's scope (403). The tokens are static, from `.secrets/mcp_tokens.json`.
"""

import hashlib
import hmac
import json
from pathlib import Path
from typing import Annotated, Literal

import pydantic
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from pydantic import BaseModel, ConfigDict, Field

from vca.mcp_servers import SERVERS

Server = Literal["fabric-rw", "fabric-ro", "probe"]
Scope = Literal["fabric:write", "fabric:read", "probe:run"]


class AuthError(ValueError):
    """A token file that is missing or malformed. Never carries a token value."""


class TokenEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    client_id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,31}$")]
    server: Server
    scopes: list[Scope]
    token: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$", repr=False)]


class TokenFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tokens: list[TokenEntry]


def url(server: str, port: int | None = None) -> str:
    return f"http://127.0.0.1:{port or SERVERS[server][0]}/mcp"


def load_tokens(path: Path) -> list[TokenEntry]:
    path = Path(path)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        raise AuthError(f"{path} is missing: run make secrets first") from None
    except ValueError:
        raise AuthError(f"{path} is not valid JSON") from None
    try:
        entries = TokenFile.model_validate(data).tokens
    except pydantic.ValidationError as e:
        # loc and msg only: the input would be the token itself
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise AuthError(f"{path}: {where}: {first['msg']}") from None
    if len({e.token for e in entries}) != len(entries):
        raise AuthError(f"{path} holds the same token twice")
    return entries


class StaticTokenVerifier:
    """Maps a bearer token to its client, scopes and resource. Every entry is compared in constant
    time, with no early exit, so the time taken says nothing about which token was close."""

    def __init__(self, entries: list[TokenEntry], ports: dict[str, int] | None = None):
        self.entries, self.ports = list(entries), dict(ports or {})

    async def verify_token(self, token: str) -> AccessToken | None:
        presented = token.encode()
        found = None
        for entry in self.entries:
            if hmac.compare_digest(entry.token.encode(), presented):
                found = entry
        if found is None:
            return None
        return AccessToken(
            token=token,
            client_id=found.client_id,
            scopes=list(found.scopes),
            resource=url(found.server, self.ports.get(found.server)),
        )


def auth_settings(server: str, port: int | None = None) -> AuthSettings:
    """No authorization server runs: the issuer URL only has to be well formed."""
    port = port or SERVERS[server][0]
    return AuthSettings(
        issuer_url=f"http://127.0.0.1:{port}",
        resource_server_url=url(server, port),
        required_scopes=[SERVERS[server][1]],
        validate_token_resource=True,
    )


def sign(key: str, change_id: str, plan_hash: str) -> str:
    """The approval token for one plan: HMAC-SHA256 over `change_id|plan_hash`, hex."""
    return hmac.new(key.encode(), f"{change_id}|{plan_hash}".encode(), hashlib.sha256).hexdigest()


def verify(key: str, change_id: str, plan_hash: str, token: str | None) -> bool:
    if not isinstance(token, str) or not token:
        return False
    return hmac.compare_digest(sign(key, change_id, plan_hash).encode(), token.encode())
