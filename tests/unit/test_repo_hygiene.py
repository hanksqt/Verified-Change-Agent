import re
import subprocess
from pathlib import Path, PurePosixPath

import pytest

REPO = Path(__file__).resolve().parents[2]
GEN_INIT = "src/vca/device/_gen/__init__.py"
LOCAL_DIRS = {".claude", ".secrets", "run"}
# Built at runtime so this file never contains the header it looks for.
DASHES = b"-" * 5
PEM_PRIVATE_KEY = re.compile(DASHES + rb"BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY" + DASHES)


def violations(paths, read):
    """Tracked paths that must never be committed (CLAUDE.md hard rule 1), plus private keys."""
    found = []
    for path in paths:
        parts = PurePosixPath(path).parts
        if (
            parts[-1] == "CLAUDE.md"
            or LOCAL_DIRS.intersection(parts[:-1])
            or (path.startswith("src/vca/device/_gen/") and path != GEN_INIT)
            or path.endswith((".key", ".pem"))
        ):
            found.append(path)
        elif PEM_PRIVATE_KEY.search(read(path)):
            found.append(f"{path}: private key header")
    return found


@pytest.mark.parametrize(
    "path",
    [
        "CLAUDE.md",
        "docs/CLAUDE.md",
        ".claude/settings.local.json",
        ".secrets/x",
        "run/startup/leaf1.cli",
        "src/vca/device/_gen/gnmi_pb2.py",
        "lab/leaf1.key",
        "lab/ca.pem",
    ],
)
def test_local_secret_and_generated_paths_are_flagged(path):
    assert violations([path], lambda p: b"") == [path]


def test_a_tracked_file_holding_a_private_key_header_is_flagged():
    key = DASHES + b"BEGIN RSA PRIVATE KEY" + DASHES + b"\nMIIE...\n"
    assert violations(["notes.txt"], lambda p: key) == ["notes.txt: private key header"]


def test_the_gen_package_init_and_ordinary_files_are_allowed():
    paths = [GEN_INIT, "src/vca/paths.py", "docs/runbook.md", "tests/unit/test_repo_hygiene.py"]
    assert violations(paths, lambda p: b"-----BEGIN CERTIFICATE-----\n") == []


def test_the_tracked_tree_is_clean():
    # Fixed git command with no outside input, so the subprocess rules do not apply.
    git = ["git", "ls-files", "-z"]  # noqa: S607
    out = subprocess.run(git, cwd=REPO, capture_output=True, check=True).stdout.decode()  # noqa: S603
    tracked = [p for p in out.split("\0") if p and (REPO / p).is_file()]

    assert tracked, "git ls-files returned nothing"
    assert violations(tracked, lambda p: (REPO / p).read_bytes()) == []
