from pathlib import Path

import pytest

TESTS = Path(__file__).parent
LAYERS = {"unit", "sim", "e2e_sim", "lab"}


def pytest_collection_modifyitems(items):
    # Mark by folder so a test file without a marker still runs under -m "unit or sim".
    for item in items:
        if not item.path.is_relative_to(TESTS):
            continue
        parts = item.path.relative_to(TESTS).parts
        if parts[0] in LAYERS:
            item.add_marker(getattr(pytest.mark, parts[0]))
