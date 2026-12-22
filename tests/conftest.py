import subprocess

import pytest

from unlatched import sandbox
from unlatched.compose import LABEL


@pytest.fixture(autouse=True)
def state_dir(tmp_path, monkeypatch):
    """Keep run folders out of the real home folder."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    return tmp_path / "state" / "unlatched"


@pytest.fixture
def run_id():
    """A run that is always cleaned up, also when the test fails."""
    run_id = sandbox.new_run_id()
    yield run_id
    sandbox.cleanup(run_id)


def docker(*args):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def docker_objects(run_id):
    """Everything Docker still has from this run."""
    label = f"label={LABEL}={run_id}"
    return [
        *docker("ps", "-aq", "--filter", label).split(),
        *docker("network", "ls", "-q", "--filter", label).split(),
        *docker("volume", "ls", "-q", "--filter", label).split(),
    ]
