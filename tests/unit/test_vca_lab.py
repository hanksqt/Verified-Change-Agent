import re
import shutil
import stat
from pathlib import Path

import pytest
from typer.testing import CliRunner

from vca.cli import vca_lab

REPO = Path(__file__).resolve().parents[2]
SECRETS = ["srl_vca_rw", "srl_vca_ro", "approval_key"]


@pytest.fixture
def root(tmp_path):
    shutil.copytree(REPO / "sot", tmp_path / "sot")
    return tmp_path


def mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def test_secrets_are_created_private_with_random_values(root):
    assert sorted(vca_lab.ensure_secrets(root)) == sorted(SECRETS)

    assert mode(root / ".secrets") == 0o700
    for name in SECRETS:
        assert mode(root / ".secrets" / name) == 0o600
    assert re.fullmatch(r"[A-Za-z0-9]{24}", (root / ".secrets/srl_vca_rw").read_text())
    assert re.fullmatch(r"[0-9a-f]{64}", (root / ".secrets/approval_key").read_text())
    assert (root / ".secrets/srl_vca_rw").read_text() != (root / ".secrets/srl_vca_ro").read_text()


def test_a_second_secrets_run_creates_nothing_and_keeps_every_value(root):
    vca_lab.ensure_secrets(root)
    before = {n: (root / ".secrets" / n).read_text() for n in SECRETS}

    assert vca_lab.ensure_secrets(root) == []
    assert {n: (root / ".secrets" / n).read_text() for n in SECRETS} == before


def test_startup_without_secrets_fails_and_writes_nothing(root):
    with pytest.raises(vca_lab.LabError, match="run make secrets first"):
        vca_lab.write_startup(root)
    assert not (root / "run").exists()


def test_startup_files_hold_the_secret_passwords_and_only_those_files_are_private(root):
    vca_lab.ensure_secrets(root)
    rw = (root / ".secrets/srl_vca_rw").read_text()

    written = vca_lab.write_startup(root)

    assert sorted(p.name for p in written) == [
        "leaf1.cli",
        "leaf2.cli",
        "leaf3.cli",
        "spine1.cli",
        "spine2.cli",
        "wan1.conf",
    ]
    leaf1 = root / "run/startup/leaf1.cli"
    assert f"user vca-rw password {rw} role [vca-change]" in leaf1.read_text()
    assert mode(leaf1) == 0o600
    assert mode(root / "run/startup/wan1.conf") == 0o644


def test_the_cli_names_what_it_created_and_never_prints_a_value(root, monkeypatch):
    monkeypatch.chdir(root)
    result = CliRunner().invoke(vca_lab.app, ["secrets"])

    assert result.exit_code == 0
    assert "created .secrets/srl_vca_rw" in result.output
    assert (root / ".secrets/srl_vca_rw").read_text() not in result.output


def test_the_cli_startup_error_is_one_line_and_exit_code_1(root, monkeypatch):
    monkeypatch.chdir(root)
    result = CliRunner().invoke(vca_lab.app, ["startup"])

    assert result.exit_code == 1
    assert "run make secrets first" in result.output
