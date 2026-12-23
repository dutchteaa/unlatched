import os
import re
import subprocess
import time
from pathlib import Path

import pytest

from unlatched import sandbox
from unlatched.cli import Prompts
from unlatched.compose import LABEL, add_dns, add_proxy, build_sandbox

TINY = Path(__file__).parent / "apps" / "tiny" / "docker-compose.yml"
CANARY = "unlatched-0a1b2c3d"


class FakePerson(Prompts):
    """Accepts every suggestion and remembers what was on the screen."""

    def __init__(self, agree=True, answers=(), steps=(), interactive=True):
        self.agree, self.answers, self.steps = agree, list(answers), list(steps)
        self.interactive = interactive
        self.screen, self.questions = "", []

    def show(self, text=""):
        self.screen += text + "\n"

    def confirm(self, question):
        self.screen += question + "\n"
        return self.agree if isinstance(self.agree, bool) else self.agree.pop(0)

    def ask(self, question, default=None):
        self.questions.append((question, default))
        return self.answers.pop(0) if self.answers else default

    def wait(self, text):
        """Do the next step in the "browser", then press Enter."""
        if self.steps:
            self.steps.pop(0)(address(self))


def address(person):
    ready = person.screen.partition("The app is ready")[2]
    return re.search(r"http://127\.0\.0\.1:\d+", ready)[0]


def eventually(check, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.05)
    raise AssertionError("this never happened")


@pytest.fixture(autouse=True)
def state_dir(request, tmp_path, monkeypatch):
    """Keep run folders out of the real home folder."""
    if "tiny" in request.fixturenames:
        return None  # the shared app already has its own folder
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


def start(run_id, compose_file=TINY, entry=("web", 8000), timeout=60):
    folder = sandbox.create_run_dir(run_id)
    parsed = sandbox.parse_compose(compose_file)
    built = build_sandbox(
        parsed.project, compose_dir=compose_file.parent, run_id=run_id, run_dir=folder
    )
    port = sandbox.free_port()
    user = f"{os.getuid()}:{os.getgid()}"
    compose = add_proxy(
        built.compose,
        run_id=run_id,
        addon=sandbox.ADDON,
        recordings=sandbox.recording_file(run_id).parent,
        user=user,
        canary=CANARY,
        entry=entry,
        port=port,
    )
    notes = sandbox.lookups_file(run_id).parent
    compose = add_dns(compose, run_id=run_id, script=sandbox.LOOKUPS, notes=notes, user=user)
    sandbox.pull_images([s["image"] for s in compose["services"].values()])
    sandbox.start(run_id, compose, built.copies)
    url = f"http://127.0.0.1:{port}"
    sandbox.wait_until_ready(run_id, url, entry[0], timeout=timeout)
    return url


@pytest.fixture(scope="module")
def tiny(tmp_path_factory):
    """One running app for all tests that only look at it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))
        run_id = sandbox.new_run_id()
        try:
            yield run_id, start(run_id)
        finally:
            sandbox.cleanup(run_id)


def container(run_id, service):
    return docker(
        *("ps", "-q", "--filter", f"label={LABEL}={run_id}"),
        *("--filter", f"label=com.docker.compose.service={service}"),
    )
