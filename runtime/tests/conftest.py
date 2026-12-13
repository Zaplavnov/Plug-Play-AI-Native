from pathlib import Path

import pytest

from pnp_runtime.package import load_package

# Example package produced by the integration workflow for Task Tracker.
FIXTURE = Path(__file__).parents[2] / "integration" / "tasktracker-integration.json"


@pytest.fixture
def package():
    return load_package(FIXTURE)


@pytest.fixture
def operations(package):
    return {op.capability_id: op for op in package.operations}
