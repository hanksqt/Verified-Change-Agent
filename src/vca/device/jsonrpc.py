"""SR Linux JSON-RPC client over HTTPS verified with the lab CA (Section 2.5).

SR Linux answers errors with HTTP 200 and `{"error": {"code", "message"}}`; those become
JsonRpcError with the device's message. Credentials go only in HTTP basic auth.
"""

import itertools
import ssl
from collections.abc import Iterable
from pathlib import Path

import httpx

Op = tuple[str, str, object]


class JsonRpcError(Exception):
    """A JSON-RPC call failed. `status` is the HTTP status when the call got one."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def _commands(ops: Iterable[Op]) -> list[dict]:
    out = []
    for action, path, value in ops:
        if action not in ("update", "replace", "delete"):
            raise ValueError(f"unknown op {action!r}")
        command = {"action": action, "path": path}
        if action != "delete":
            command["value"] = value
        out.append(command)
    return out


class JsonRpcClient:
    def __init__(
        self,
        host: str,
        ca_file: Path | None,
        username: str,
        password: str,
        timeout: float = 10.0,
        transport: httpx.BaseTransport | None = None,
    ):
        verify = ssl.create_default_context(cafile=str(ca_file)) if ca_file else True
        self.host = host
        self._ids = itertools.count(1)
        self._http = httpx.Client(
            base_url=f"https://{host}",
            auth=(username, password),
            verify=verify,
            timeout=timeout,
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"JsonRpcClient({self.host!r})"

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> JsonRpcClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def reply(self, method: str, params: dict) -> dict:
        """The device's whole JSON-RPC reply, error or not (for evidence and fixtures)."""
        body = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params}
        where = f"{self.host} {method}"
        try:
            resp = self._http.post("/jsonrpc", json=body)
        except httpx.HTTPError as e:
            raise JsonRpcError(f"{where}: {type(e).__name__}: {e}") from None
        if resp.status_code != 200:
            raise JsonRpcError(f"{where}: HTTP {resp.status_code}", resp.status_code)
        try:
            data = resp.json()
        except ValueError:
            data = None
        if not isinstance(data, dict) or not ("result" in data or "error" in data):
            raise JsonRpcError(f"{where}: not a JSON-RPC reply", resp.status_code)
        return data

    def _call(self, method: str, params: dict) -> list:
        data = self.reply(method, params)
        if "error" in data:
            message = (data["error"] or {}).get("message", "no message")
            raise JsonRpcError(f"{self.host} {method}: {message}", 200)
        return data["result"]

    def get(self, paths: list[str], datastore: str = "state") -> list:
        return self._call("get", {"commands": [{"path": p, "datastore": datastore} for p in paths]})

    def validate(self, ops: Iterable[Op]) -> None:
        """Raises JsonRpcError with the device's reason when the change would not commit."""
        self._call("validate", {"commands": _commands(ops)})

    def diff(self, ops: Iterable[Op]) -> str:
        """What the change would alter against running, as CLI-style lines with + and -."""
        result = self._call("diff", {"output-format": "text", "commands": _commands(ops)})
        return "".join(r for r in result if isinstance(r, str))

    def set(self, ops: Iterable[Op], confirm_timeout: int | None = None) -> list:
        params: dict = {"commands": _commands(ops)}
        if confirm_timeout is not None:
            params["confirm-timeout"] = confirm_timeout
        return self._call("set", params)

    def tools(self, path: str) -> list:
        """Run a tools command, such as /system/configuration/confirmed-accept."""
        return self._call(
            "set", {"datastore": "tools", "commands": [{"action": "update", "path": path}]}
        )

    def cli(self, commands: list[str]) -> list:
        return self._call("cli", {"commands": commands, "output-format": "text"})
