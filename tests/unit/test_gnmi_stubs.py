from google.protobuf.duration_pb2 import Duration

from vca.device._gen import gnmi_ext_pb2, gnmi_pb2, gnmi_pb2_grpc


def test_set_request_with_commit_confirmed_round_trips_through_bytes():
    req = gnmi_pb2.SetRequest(
        extension=[
            gnmi_ext_pb2.Extension(
                commit=gnmi_ext_pb2.Commit(
                    id="chg-0001",
                    commit=gnmi_ext_pb2.CommitRequest(rollback_duration=Duration(seconds=120)),
                )
            )
        ]
    )

    parsed = gnmi_pb2.SetRequest.FromString(req.SerializeToString())

    commit = parsed.extension[0].commit
    assert commit.id == "chg-0001"
    assert commit.WhichOneof("action") == "commit"
    assert commit.commit.rollback_duration.seconds == 120


class _RecordingChannel:
    def __init__(self):
        self.methods = []

    def _record(self, method, *args, **kwargs):
        self.methods.append(method)

    unary_unary = unary_stream = stream_unary = stream_stream = _record


def test_grpc_stub_calls_set_on_the_gnmi_package_service_path():
    channel = _RecordingChannel()

    gnmi_pb2_grpc.gNMIStub(channel)

    assert "/gnmi.gNMI/Set" in channel.methods


def test_gnmi_proto_imports_gnmi_ext_from_the_vca_package():
    assert "vca/device/_gen/gnmi_ext.proto" in [d.name for d in gnmi_pb2.DESCRIPTOR.dependencies]
