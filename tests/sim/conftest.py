import pytest

from vca.device.gnmi import GnmiClient
from vca.sim.gnmi_server import SimDevice, make_tls, serve

PASSWORD = "SimPassword1"


class Sim:
    def __init__(self, fabric, ca):
        self.fabric, self.ca = fabric, ca

    def client(self, name, password=PASSWORD):
        return GnmiClient(self.fabric.address[name], self.ca, "vca-rw", password, timeout=5)


@pytest.fixture(scope="session")
def tls(tmp_path_factory):
    directory = tmp_path_factory.mktemp("tls")
    return directory, make_tls(directory)


@pytest.fixture
def sim(tls):
    directory, ca = tls
    devices = {name: SimDevice(name, users={"vca-rw": PASSWORD}) for name in ("leaf1", "leaf2")}
    fabric = serve(devices, directory)
    yield Sim(fabric, ca)
    fabric.stop()
