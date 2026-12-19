import json
from pathlib import Path

import pytest

from vca.device.gnmi import UnavailableError
from vca.device.values import entries

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "srl-26.7.2"


class FixtureReader:
    """A checks Reader over recorded gNMI answers, `<folder>/<node>-<catalog name>.json`.

    `answers` replaces single reads, `down` lists switches that refuse every read. Config reads
    come from `<config_folder>/config-reads.json` (C1); a path not recorded there reads as absent.
    """

    def __init__(self, folder="services", answers=None, down=(), config_folder=None, configs=None):
        self.folder, self.answers, self.down = folder, dict(answers or {}), set(down)
        path = FIXTURES / (config_folder or folder) / "config-reads.json"
        self.recorded_config = json.loads(path.read_text()) if path.exists() else {}
        self.configs = dict(configs or {})

    def config(self, node, paths):
        if node in self.down:
            raise UnavailableError(f"clab-vca-{node}:57400: connection refused")
        mine = self.recorded_config.get(node, {})
        return {p: self.configs.get((node, p), mine.get(p, [])) for p in paths}

    def read(self, node, name):
        if node in self.down:
            raise UnavailableError(f"clab-vca-{node}:57400: connection refused")
        if (node, name) in self.answers:
            return self.answers[(node, name)]
        data = json.loads((FIXTURES / self.folder / f"{node}-{name}.json").read_text())
        return entries([tuple(u) for u in data["updates"]], data["pattern"])


@pytest.fixture
def recorded():
    return FixtureReader
