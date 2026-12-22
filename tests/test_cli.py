"""The whole flow, with `httpx` in place of a person, and what happens when it is cut short."""

import json
import os
import re
import signal
import subprocess
import sys
import time

import httpx
import pytest
from conftest import TINY, docker_objects
from typer.testing import CliRunner

from unlatched import sandbox
from unlatched.cli import Prompts, app, run_app, tunnel_command
from unlatched.compose import ComposeError

UNLATCHED = [sys.executable, "-m", "unlatched.cli"]


class FakePerson(Prompts):
    """Accepts every suggestion and remembers what was on the screen."""

    def __init__(self, agree=True, answers=(), steps=()):
        self.agree, self.answers, self.steps = agree, list(answers), list(steps)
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


@pytest.fixture
def compose_file(tmp_path):
    def _write(services):
        path = tmp_path / "docker-compose.yml"
        path.write_text(json.dumps({"services": services}))
        return path

    return _write


# --- Before anything starts -------------------------------------------------


@pytest.mark.docker
def test_saying_no_starts_nothing(compose_file, state_dir):
    person = FakePerson(agree=False)
    path = compose_file({"web": {"image": "a", "privileged": True, "restart": "always"}})
    with pytest.raises(KeyboardInterrupt):
        run_app(path, person)
    assert "privileged" in person.screen
    assert "restart" in person.screen
    assert not state_dir.exists() or not list(state_dir.iterdir())


@pytest.mark.docker
def test_errors_exit_with_2(compose_file):
    # 1 means "found something", so a failure must never use it.
    path = compose_file({"web": {"build": "."}})
    for args in ([str(path)], ["gone.yml"], ["clean", "not-a-run"], ["--nope"]):
        assert CliRunner().invoke(app, args).exit_code == 2, args


@pytest.mark.docker
def test_unexpected_errors_and_closed_input_exit_with_2(compose_file, monkeypatch):
    path = compose_file({"web": {"image": "a"}})
    assert CliRunner().invoke(app, [str(path)], input="").exit_code == 2
    monkeypatch.setattr(sandbox, "parse_compose", lambda *a: 1 / 0)
    assert CliRunner().invoke(app, [str(path)]).exit_code == 2


def test_options_work_before_the_file_name():
    result = CliRunner().invoke(app, ["--keep", "gone.yml"])
    assert "gone.yml" in result.output


@pytest.mark.parametrize(
    ("connection", "command"),
    [
        ("", None),
        ("10.0.0.2 50000 10.0.0.1 22", "ssh -N -L 4000:127.0.0.1:4000 me@10.0.0.1"),
        ("10.0.0.2 50000 10.0.0.1 2222", "ssh -N -L 4000:127.0.0.1:4000 -p 2222 me@10.0.0.1"),
    ],
)
def test_people_on_ssh_get_a_tunnel_command(connection, command):
    assert tunnel_command(connection, "me", 4000) == command


# --- The whole flow ---------------------------------------------------------


@pytest.mark.docker
def test_the_whole_flow(state_dir, monkeypatch):
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 50000 10.0.0.1 22")
    seen = {}

    def before_login(url):
        home = httpx.get(url).text
        assert 'href="/login"' in home
        login = httpx.get(f"{url}/login").text
        assert '<form method="post" action="/login"' in login
        # APP_URL was the live address. The replacement must point at the sandbox.
        assert httpx.get(f"{url}/away").headers["location"] == f"{url}/login"
        [seen["run"]] = [p.name for p in state_dir.iterdir()]
        assert docker_objects(seen["run"])

    def logged_in(url):
        link = re.search(r"http://\S+/__unlatched__/canary\.txt", person.screen)[0]
        canary = httpx.get(link).text
        page = browser.post(f"{url}/login", data={"name": "me", "password": "x"})
        assert page.url.path == "/notes"
        assert 'action="/logout"' in page.text
        assert canary in browser.post(f"{url}/note", data={"text": canary}).text
        page = browser.post(f"{url}/upload", files={"file": (f"{canary}.txt", canary)})
        assert f'href="/files/{canary}.txt"' in page.text
        assert browser.get(f"{url}/files/{canary}.txt").text == canary
        assert httpx.get(f"{url}/files/{canary}.txt").status_code == 401

    def after_logout(url):
        assert browser.post(f"{url}/logout").url.path == "/login"
        assert browser.get(f"{url}/notes").status_code == 401

    person = FakePerson(steps=[before_login, logged_in, after_logout])
    with httpx.Client(follow_redirects=True) as browser:
        run_app(TINY, person)

    assert person.steps == []
    assert "https://tiny.example.com" in person.screen
    assert "server.py" in person.screen
    # The address is on the screen before it works, and on SSH it is not the browser's machine.
    before, ready = person.screen.split("The app is ready")
    assert "does not work yet" in before
    assert "ssh -N -L " in ready
    assert "private window" in ready
    assert "anyway?" not in ready
    summary = ready.partition("Recorded")[2]
    assert "before login: 3 requests, 3 different pages to test" in summary
    assert "logged in: 8 requests, 2 different pages to test" in summary
    assert "3 skipped: can change something (POST)" in summary
    assert "after logout: 3 requests, 2 different pages to test" in summary
    # Rule 7: this version has no checks, so it must not look like a clean result.
    assert "did not look for leaks" in summary
    assert docker_objects(seen["run"]) == []
    assert list(state_dir.iterdir()) == []


@pytest.mark.docker
def test_a_step_that_was_not_finished_can_be_done_again():
    visits = []

    def forget(url):
        visits.append("forgot")

    def visit(url):
        visits.append("visited")
        httpx.get(url, headers={"Cookie": "other=app"})

    def use_canary(url):
        canary = re.search(r"unlatched-[0-9a-f]{8}", person.screen)[0]
        httpx.post(f"{url}/note", content=canary)

    # yes: start, no: nothing recorded, no: canary not used, yes: skip the last step.
    person = FakePerson(
        agree=[True, False, False, True], steps=[forget, visit, visit, use_canary, forget]
    )
    run_app(TINY, person)
    assert visits == ["forgot", "visited", "visited", "forgot"]
    assert person.agree == []
    assert "did not see unlatched-" in person.screen
    assert "already sent cookies" in person.screen


@pytest.mark.docker
def test_keep_leaves_the_app_running_until_clean(state_dir):
    person = FakePerson()
    run_app(TINY, person, keep=True)
    [run] = [p.name for p in state_dir.iterdir()]
    try:
        assert "hello from tiny" in httpx.get(address(person)).text
        assert f"unlatched clean {run}" in person.screen
        assert CliRunner().invoke(app, ["clean", run], input="n\n").exit_code == 0
        assert docker_objects(run)
        assert CliRunner().invoke(app, ["clean", run], input="y\n").exit_code == 0
        assert docker_objects(run) == []
    finally:
        sandbox.cleanup(run)


@pytest.mark.docker
def test_a_failed_start_shows_logs_and_a_cause_and_cleans_up(compose_file, state_dir):
    path = compose_file(
        {
            "web": {
                "image": "python:3-alpine",
                "command": ["sh", "-c", "echo mount: Operation not permitted; exit 1"],
                "cap_add": ["SYS_ADMIN"],
                "expose": ["80"],
            }
        }
    )
    person = FakePerson()
    with pytest.raises(sandbox.SandboxError):
        run_app(path, person, keep=True)
    assert "mount: Operation not permitted" in person.screen
    assert "cap_add" in person.screen.split("Likely cause")[1]
    assert list(state_dir.iterdir()) == []


@pytest.mark.docker
def test_the_user_chooses_when_the_entry_is_unclear(compose_file):
    path = compose_file({"a": {"image": "x", "ports": ["1:80", "2:81"]}, "b": {"image": "y"}})
    person = FakePerson(answers=["nonsense", "9"])
    with pytest.raises(ComposeError, match="--service and --port"):
        run_app(path, person)
    assert "a, port 80" in person.screen
    assert "a, port 81" in person.screen


# --- Cut short --------------------------------------------------------------


def launch(state_dir):
    """Start the real command, with answers for its questions, and wait for the run folder."""
    process = subprocess.Popen(
        [*UNLATCHED, str(TINY)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    process.stdin.write("y\n\n")  # continue, and accept the suggested address
    process.stdin.flush()
    return process, eventually(lambda: [p.name for p in state_dir.glob("*")])[0]


def eventually(check, timeout=40):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.05)
    raise AssertionError("this never happened")


def read_until(process, text):
    output = ""
    while text not in output:
        character = process.stdout.read(1)
        assert character, f"ended early:\n{output}"
        output += character


@pytest.mark.docker
@pytest.mark.parametrize("signal_number", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_stopping_while_the_app_runs_cleans_up(state_dir, signal_number):
    process, run = launch(state_dir)
    try:
        read_until(process, "Press Enter when the login page is open")
        assert docker_objects(run)
        process.send_signal(signal_number)
        time.sleep(0.1)
        process.send_signal(signal.SIGINT)  # impatient people press it twice
        assert process.wait(30) == 2
        assert docker_objects(run) == []
        assert list(state_dir.iterdir()) == []
    finally:
        process.kill()
        sandbox.cleanup(run)


@pytest.mark.docker
def test_ctrl_c_while_starting_cleans_up(state_dir):
    process, run = launch(state_dir)
    try:
        # The compose file is written right before `docker compose up`.
        eventually((state_dir / run / "compose.json").exists)
        time.sleep(0.4)
        process.send_signal(signal.SIGINT)
        assert process.wait(30) == 2
        time.sleep(1)  # Docker could still finish something in the background
        assert docker_objects(run) == []
        assert list(state_dir.iterdir()) == []
    finally:
        process.kill()
        sandbox.cleanup(run)


@pytest.mark.docker
def test_clean_removes_what_a_crash_left_behind(state_dir):
    process, run = launch(state_dir)
    try:
        read_until(process, "Press Enter when the login page is open")
        process.kill()
        process.wait(10)
        assert docker_objects(run)
        assert run in sandbox.leftover_runs()
        result = CliRunner().invoke(app, ["clean", run], input="y\n")
        assert result.exit_code == 0, result.output
        assert docker_objects(run) == []
        assert list(state_dir.iterdir()) == []
    finally:
        process.kill()
        sandbox.cleanup(run)
