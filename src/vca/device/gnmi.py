"""Sync gNMI client for SR Linux over TLS verified with the lab CA (Section 2.4).

Credentials travel as gRPC metadata only. Every unary call has a deadline (10 s by default). Values
are JSON_IETF. gRPC errors become the small hierarchy below; their text is the device's, never ours.
"""

import json
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

import grpc
from google.protobuf.duration_pb2 import Duration

from vca.device import pathparse
from vca.device._gen import gnmi_ext_pb2, gnmi_pb2, gnmi_pb2_grpc


class DeviceError(Exception):
    """A device call failed. `code` is the gRPC status code."""

    code: grpc.StatusCode | None = None


class AuthError(DeviceError):
    pass


class NotFoundError(DeviceError):
    pass


class InvalidError(DeviceError):
    pass


class UnavailableError(DeviceError):
    pass


class AbortedError(DeviceError):
    pass


_ERRORS = {
    grpc.StatusCode.UNAUTHENTICATED: AuthError,
    grpc.StatusCode.PERMISSION_DENIED: AuthError,
    grpc.StatusCode.NOT_FOUND: NotFoundError,
    grpc.StatusCode.INVALID_ARGUMENT: InvalidError,
    grpc.StatusCode.UNAVAILABLE: UnavailableError,
    grpc.StatusCode.DEADLINE_EXCEEDED: UnavailableError,
    grpc.StatusCode.FAILED_PRECONDITION: AbortedError,
    grpc.StatusCode.ABORTED: AbortedError,
}

Update = tuple[str, object]
Op = tuple[str, str, object]


def error_from(target: str, rpc: str, err: grpc.RpcError) -> DeviceError:
    code = err.code()
    exc = _ERRORS.get(code, DeviceError)(f"{target} {rpc}: {code.name}: {err.details() or ''}")
    exc.code = code
    return exc


def decode(typed: gnmi_pb2.TypedValue) -> object:
    kind = typed.WhichOneof("value")
    if kind in ("json_ietf_val", "json_val"):
        return json.loads(getattr(typed, kind))
    return getattr(typed, kind) if kind else None


def set_request(
    ops: Iterable[Op], commit: gnmi_ext_pb2.Commit | None = None
) -> gnmi_pb2.SetRequest:
    """One SetRequest, one transaction on SR Linux. Ops are (update|replace|delete, path, value)."""
    req = gnmi_pb2.SetRequest()
    for action, path, value in ops:
        if action == "delete":
            req.delete.append(pathparse.parse(path))
        elif action in ("update", "replace"):
            val = gnmi_pb2.TypedValue(json_ietf_val=json.dumps(value).encode())
            getattr(req, action).append(gnmi_pb2.Update(path=pathparse.parse(path), val=val))
        else:
            raise ValueError(f"unknown set op {action!r}")
    if commit is not None:
        req.extension.append(gnmi_ext_pb2.Extension(commit=commit))
    return req


def _duration(seconds: int) -> Duration:
    if seconds <= 0:
        raise ValueError(f"rollback window must be positive, got {seconds}")
    return Duration(seconds=seconds)


def commit_start(commit_id: str, seconds: int) -> gnmi_ext_pb2.Commit:
    """Start a confirmed commit: the device reverts it unless confirmed within `seconds`."""
    request = gnmi_ext_pb2.CommitRequest(rollback_duration=_duration(seconds))
    return gnmi_ext_pb2.Commit(id=commit_id, commit=request)


def _updates(notification: gnmi_pb2.Notification) -> list[Update]:
    prefix = list(notification.prefix.elem)
    return [
        (pathparse.to_string(gnmi_pb2.Path(elem=prefix + list(u.path.elem))), decode(u.val))
        for u in notification.update
    ]


class GnmiClient:
    def __init__(
        self,
        target: str,
        ca_file: Path | None,
        username: str,
        password: str,
        timeout: float = 10.0,
    ):
        root = Path(ca_file).read_bytes() if ca_file else None
        self.target, self.timeout = target, timeout
        self._channel = grpc.secure_channel(target, grpc.ssl_channel_credentials(root))
        self._stub = gnmi_pb2_grpc.gNMIStub(self._channel)
        self._metadata = (("username", username), ("password", password))

    def __repr__(self) -> str:
        return f"GnmiClient({self.target!r})"

    def close(self) -> None:
        self._channel.close()

    def __enter__(self) -> GnmiClient:
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _call(self, rpc: str, request):
        try:
            return getattr(self._stub, rpc)(request, metadata=self._metadata, timeout=self.timeout)
        except grpc.RpcError as e:
            raise error_from(self.target, rpc, e) from None

    def capabilities(self) -> gnmi_pb2.CapabilityResponse:
        return self._call("Capabilities", gnmi_pb2.CapabilityRequest())

    def get(self, paths: list[str], type: str = "ALL", encoding: str = "JSON_IETF") -> list[Update]:
        req = gnmi_pb2.GetRequest(
            path=[pathparse.parse(p) for p in paths],
            type=gnmi_pb2.GetRequest.DataType.Value(type),
            encoding=gnmi_pb2.Encoding.Value(encoding),
        )
        resp = self._call("Get", req)
        return [u for n in resp.notification for u in _updates(n)]

    def set(
        self, ops: Iterable[Op], commit: gnmi_ext_pb2.Commit | None = None
    ) -> gnmi_pb2.SetResponse:
        return self._call("Set", set_request(ops, commit))

    def confirm(self, commit_id: str) -> gnmi_pb2.SetResponse:
        commit = gnmi_ext_pb2.Commit(id=commit_id, confirm=gnmi_ext_pb2.CommitConfirm())
        return self.set([], commit)

    def cancel(self, commit_id: str) -> gnmi_pb2.SetResponse:
        commit = gnmi_ext_pb2.Commit(id=commit_id, cancel=gnmi_ext_pb2.CommitCancel())
        return self.set([], commit)

    def set_rollback_duration(self, commit_id: str, seconds: int) -> gnmi_pb2.SetResponse:
        action = gnmi_ext_pb2.CommitSetRollbackDuration(rollback_duration=_duration(seconds))
        return self.set([], gnmi_ext_pb2.Commit(id=commit_id, set_rollback_duration=action))

    def _subscription(self, paths: list[str], mode: str) -> gnmi_pb2.SubscribeRequest:
        stream = mode == "STREAM"
        return gnmi_pb2.SubscribeRequest(
            subscribe=gnmi_pb2.SubscriptionList(
                mode=gnmi_pb2.SubscriptionList.Mode.Value(mode),
                encoding=gnmi_pb2.JSON_IETF,
                subscription=[
                    gnmi_pb2.Subscription(
                        path=pathparse.parse(p),
                        mode=gnmi_pb2.ON_CHANGE if stream else gnmi_pb2.TARGET_DEFINED,
                    )
                    for p in paths
                ],
            )
        )

    def subscribe_once(self, paths: list[str]) -> list[Update]:
        """Every current value under the paths, then the device's sync marker ends it."""
        found: list[Update] = []
        try:
            responses = self._stub.Subscribe(
                iter([self._subscription(paths, "ONCE")]),
                metadata=self._metadata,
                timeout=self.timeout,
            )
            for resp in responses:
                if resp.HasField("update"):
                    found += _updates(resp.update)
        except grpc.RpcError as e:
            raise error_from(self.target, "Subscribe", e) from None
        return found

    def subscribe_stream(
        self,
        paths: list[str],
        on_change: Callable[[str, object], None],
        stop: threading.Event,
    ) -> None:
        """Call on_change(path, value) for the current values and each change, until stop is set.

        Sets stop itself when the stream ends, so no helper thread outlives the call.
        """
        request = self._subscription(paths, "STREAM")

        def requests():
            yield request
            stop.wait()  # keep the request side open; half-closing may end the stream

        call = self._stub.Subscribe(requests(), metadata=self._metadata)
        watcher = threading.Thread(target=lambda: (stop.wait(), call.cancel()), daemon=True)
        watcher.start()
        try:
            for resp in call:
                if resp.HasField("update"):
                    for path, value in _updates(resp.update):
                        on_change(path, value)
        except grpc.RpcError as e:
            if not stop.is_set():
                raise error_from(self.target, "Subscribe", e) from None
        finally:
            stop.set()


Snapshot = dict[str, list]  # op path -> [[path, value], ...] as read from the device


def read_config(client: GnmiClient, paths: list[str]) -> Snapshot:
    """Running config at each concrete path; a path the device does not have reads as []."""
    snapshot = {}
    for path in paths:
        try:
            updates = client.get([path], type="CONFIG")
        except NotFoundError:
            updates = []
        snapshot[path] = [[p, v] for p, v in updates]
    return snapshot
