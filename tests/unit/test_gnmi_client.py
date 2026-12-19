import json

import grpc
import pytest

from vca.device import gnmi
from vca.device._gen import gnmi_ext_pb2, gnmi_pb2


class FakeRpcError(grpc.RpcError):
    def __init__(self, code, details):
        self._code, self._details = code, details

    def code(self):
        return self._code

    def details(self):
        return self._details


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        (grpc.StatusCode.UNAUTHENTICATED, gnmi.AuthError),
        (grpc.StatusCode.PERMISSION_DENIED, gnmi.AuthError),
        (grpc.StatusCode.NOT_FOUND, gnmi.NotFoundError),
        (grpc.StatusCode.INVALID_ARGUMENT, gnmi.InvalidError),
        (grpc.StatusCode.UNAVAILABLE, gnmi.UnavailableError),
        (grpc.StatusCode.DEADLINE_EXCEEDED, gnmi.UnavailableError),
        # Appendix B.2: a second commit while one is pending is FAILED_PRECONDITION.
        (grpc.StatusCode.FAILED_PRECONDITION, gnmi.AbortedError),
        (grpc.StatusCode.ABORTED, gnmi.AbortedError),
        (grpc.StatusCode.INTERNAL, gnmi.DeviceError),
    ],
)
def test_grpc_status_codes_map_to_the_exception_hierarchy(code, kind):
    err = gnmi.error_from("clab-vca-leaf1:57400", "Set", FakeRpcError(code, "boom"))
    assert type(err) is kind
    assert isinstance(err, gnmi.DeviceError)
    assert err.code == code
    assert str(err) == f"clab-vca-leaf1:57400 Set: {code.name}: boom"


def test_the_client_never_puts_the_password_in_an_error(monkeypatch):
    client = gnmi.GnmiClient("127.0.0.1:1", ca_file=None, username="vca-ro", password="S3cretPw")
    try:
        with pytest.raises(gnmi.UnavailableError) as caught:
            client.capabilities()
    finally:
        client.close()
    assert "S3cretPw" not in str(caught.value)
    assert "S3cretPw" not in repr(client)


def test_set_request_carries_every_op_in_one_request_with_the_commit_extension():
    commit = gnmi_ext_pb2.Commit(id="chg-1", commit=gnmi_ext_pb2.CommitRequest())
    req = gnmi.set_request(
        [
            ("update", "/interface[name=ethernet-1/2]", {"description": "x"}),
            ("replace", "/system/name/host-name", "leaf1"),
            ("delete", "/interface[name=ethernet-1/3]/description", None),
        ],
        commit=commit,
    )
    assert [u.path.elem[0].key["name"] for u in req.update] == ["ethernet-1/2"]
    assert json.loads(req.update[0].val.json_ietf_val) == {"description": "x"}
    assert json.loads(req.replace[0].val.json_ietf_val) == "leaf1"
    assert [e.name for e in req.delete[0].elem] == ["interface", "description"]
    assert req.extension[0].commit == commit


def test_an_unknown_op_is_refused():
    with pytest.raises(ValueError, match="merge"):
        gnmi.set_request([("merge", "/a", 1)])


@pytest.mark.parametrize(
    ("typed", "value"),
    [
        (gnmi_pb2.TypedValue(json_ietf_val=b'{"a": 1}'), {"a": 1}),
        (gnmi_pb2.TypedValue(string_val="up"), "up"),
        (gnmi_pb2.TypedValue(uint_val=7), 7),
        (gnmi_pb2.TypedValue(bool_val=False), False),
    ],
)
def test_typed_values_decode_to_python(typed, value):
    assert gnmi.decode(typed) == value
