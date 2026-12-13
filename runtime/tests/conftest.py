from pathlib import Path

import pytest

from pnp_runtime.package import load_package

FIXTURE = Path(__file__).parent / "fixtures" / "tasktracker-integration.json"


@pytest.fixture
def package():
    return load_package(FIXTURE)


@pytest.fixture
def operations(package):
    return {op.capability_id: op for op in package.operations}
