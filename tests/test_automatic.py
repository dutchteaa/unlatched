"""The automatic browser: the whole run on an app with bugs and on the same app without them."""

import hashlib
import io
import re
import signal
import subprocess
import sys
import time
import zipfile
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest
from conftest import CANARY, FakePerson, address, docker, docker_objects, eventually, start

from unlatched import automatic, browser, sandbox
from unlatched.automatic import (
    AutomaticBrowser,
    download_packages,
    logins_from_compose,
    logins_from_logs,
)
from unlatched.classify import Verdict
from unlatched.run import Options, run_app
from unlatched.sandbox import SandboxError

APPS = Path(__file__).parent / "apps"
LEAKY = APPS / "leaky" / "docker-compose.yml"
TIGHT = APPS / "tight" / "docker-compose.yml"


# --- The words it looks for -------------------------------------------------


@pytest.mark.parametrize(
    "label", ["Delete my account", "Remove", "Reset everything", "Leave team", "Shut down"]
)
def test_dangerous_buttons_are_recognised(label):
    assert browser.DANGER.search(label)


@pytest.mark.parametrize(
    ("label", "goes_away"),
    [("Skip", True), ("Skip this step", True), ("Got it!", True), ("Skip to content", False)],
)
def test_messages_are_closed_but_a_skip_link_is_not_one(label, goes_away):
    assert bool(browser.GO_AWAY.search(label)) == goes_away


@pytest.mark.parametrize("label", ["Log out", "Sign out", "/logout", "/user/sign_out", "logoff"])
def test_logout_links_are_recognised(label):
    assert browser.LOG_OUT.search(label)


@pytest.mark.parametrize("label", ["Blog outline", "New note", "Log in"])
def test_other_links_are_not_logout(label):
    assert not browser.LOG_OUT.search(label)


def test_pages_that_are_all_alike_have_the_same_shape():
    shape = browser.shape
    assert shape("http://a/notes/12") == shape("http://a/notes/345")
    assert shape("http://a/notes?q=one&page=1") == shape("http://a/notes?page=2&q=two")
    assert shape("http://a/notes") != shape("http://a/files")
    assert shape("http://a/notes") != shape("http://a/notes?q=one")
    assert shape("http://a/#/notes/1") == shape("http://a/#/notes/2")
    assert shape("http://a/#/notes") != shape("http://a/#/files")


def test_signing_up_is_tried_again_after_a_setup_page():
    # Some apps first ask for their settings, and only then show a sign-up page.
    visitor = object.__new__(browser.Visitor)
    visitor.given_logins, visitor.only_given, visitor.tried_sign_up = [], False, True
    results = [False, True]
    visitor.use_filled_in_login = lambda: False
    visitor.sign_up = lambda: results.pop(0)
    assert visitor.enter() == {"ok": True, "how": "created an account"}


# --- Logins from the compose file -------------------------------------------


def project(**services):
    return {"services": {name: {"environment": env} for name, env in services.items()}}


def test_a_login_in_the_compose_file_is_found():
    found = logins_from_compose(project(web={"ADMIN_USER": "boss", "ADMIN_PASSWORD": "a$$b"}))
    assert found == [("boss", "a$b")]


@pytest.mark.parametrize("name", ["USERNAME", "APP_USER_NAME", "SUPERUSER_NAME", "ADMIN_EMAIL"])
def test_different_names_for_the_user_are_understood(name):
    assert logins_from_compose(project(web={name: "me", "PASSWORD": "x"})) == [("me", "x")]


def test_admin_is_tried_when_there_is_only_a_password():
    assert logins_from_compose(project(web={"ADMIN_PASSWORD": "x"})) == [("admin", "x")]


@pytest.mark.parametrize(
    ("log", "login"),
    [
        (
            "User 'boss' initialized with randomly generated password: aB3-xyz_9",
            ("boss", "aB3-xyz_9"),
        ),
        (
            "The administrator username is: root\nA temporary password is provided: Xy12345",
            ("root", "Xy12345"),
        ),
        ('level=info msg="created" password="s3cretword"', ("admin", "s3cretword")),
        ("Initial password is hunter22", ("admin", "hunter22")),
    ],
)
def test_a_password_in_the_log_of_the_app_is_found(log, login):
    assert logins_from_logs(f"starting\n{log}\nlistening on :80") == [login]


@pytest.mark.parametrize(
    "log", ["listening on port 8080", "password: no", "Checking passwords table", ""]
)
def test_other_lines_in_the_log_are_not_a_login(log):
    assert logins_from_logs(log) == []


def test_a_database_login_is_not_a_login_for_the_app():
    env = {"POSTGRES_USER": "db", "POSTGRES_PASSWORD": "x", "APP_DB_PASSWORD": "y"}
    assert logins_from_compose(project(db=env, web={"PORT": "80"}, empty=None)) == []


# --- Downloading the library ------------------------------------------------


@pytest.fixture
def package(tmp_path, monkeypatch):
    """A tiny package on a local web server."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as wheel:
        wheel.writestr("playwright/driver/node", "a program")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(content.getvalue())

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/a.whl", content.getvalue()
    server.shutdown()


def test_the_library_is_unpacked_and_can_run(package):
    url, content = package
    folder = download_packages({url: hashlib.sha256(content).hexdigest()})
    program = folder / "playwright" / "driver" / "node"
    assert program.read_text() == "a program"
    assert program.stat().st_mode & 0o100


def test_a_changed_library_is_refused(package):
    with pytest.raises(SandboxError, match="not the file we expected"):
        download_packages({package[0]: "0" * 64})
    assert not automatic.packages_dir().exists()


# --- The whole run ----------------------------------------------------------


def test_both_apps_are_the_same_apart_from_the_switch():
    # Otherwise a difference between the results could come from something else.
    leaky, tight = ((APPS / name / "server.py").read_bytes() for name in ("leaky", "tight"))
    assert leaky == tight


@pytest.mark.docker
def test_every_bug_in_leaky_is_found(state_dir):
    person = FakePerson(interactive=False)
    report = run_app(LEAKY, person)
    found = {finding.title: (finding.verdict.name, finding.paths) for finding in report.findings}

    verdict, paths = found.pop("Anyone can read this without logging in")
    assert verdict == "CONFIRMED"
    assert "/api/notes" in paths
    assert any(re.fullmatch(r"/files/\w+\.txt", path) for path in paths)
    assert any(re.fullmatch(r"/files/\w+\.png", path) for path in paths)
    assert found.pop("Anyone can list the uploaded files") == ("CONFIRMED", ["/files/"])
    verdict, paths = found.pop("You stay logged in after logging out")
    assert verdict == "CONFIRMED"
    assert "/notes" in paths
    assert found.pop("Answers without a login") == ("REVIEW", ["/api/settings"])
    assert found.pop("Shows a list of files") == ("REVIEW", ["/static/"])
    assert found == {}
    assert list(state_dir.iterdir()) == []


@pytest.mark.docker
def test_nothing_is_found_in_tight():
    report = run_app(TIGHT, FakePerson(interactive=False))
    assert report.findings == []
    # Silence only means something if the tests really happened.
    assert report.canary_seen
    assert report.verdicts[Verdict.PROTECTED] >= 5
    assert "the old session stopped working" in report.logout


@pytest.mark.docker
def test_an_app_that_is_hard_to_use_is_tested_completely():
    person = FakePerson(interactive=False)
    report = run_app(APPS / "awkward" / "docker-compose.yml", person)
    assert "created an account" in person.screen
    assert "uploaded 0 files" not in person.screen
    assert report.canary_seen
    assert "the old session stopped working" in report.logout
    assert report.findings == []


@pytest.mark.docker
def test_a_wrong_login_is_a_failure_and_not_a_clean_result(state_dir):
    with pytest.raises(SandboxError, match="did not accept"):
        run_app(TIGHT, FakePerson(interactive=False), Options(login=("nobody", "wrong")))
    assert list(state_dir.iterdir()) == []


@pytest.mark.docker
def test_a_person_takes_over_when_the_browser_cannot_get_in(monkeypatch):
    stopped = []
    close = AutomaticBrowser.close
    monkeypatch.setattr(AutomaticBrowser, "close", lambda self: (close(self), stopped.append(1)))

    def look(url):
        # An open page could keep asking for things, and that would end up in this recording.
        assert stopped
        httpx.get(url)

    # yes: start. The other steps are left out on purpose, so go on anyway.
    person = FakePerson(steps=[look])
    report = run_app(TIGHT, person, Options(login=("nobody", "wrong")))
    assert "could not get in" in person.screen
    assert person.steps == []
    assert address(person)
    assert "your own browser" in report.opened_by


@pytest.mark.docker
def test_the_browser_only_reaches_the_app(run_id):
    url = start(run_id, TIGHT, entry=("notes", 8000))
    script = (
        "import socket, sys\n"
        "for host, port in ((sys.argv[1], int(sys.argv[2])), ('1.1.1.1', 443)):\n"
        "    try: socket.create_connection((host, port), 2); print('reached', host)\n"
        "    except OSError: pass\n"
        "socket.create_connection(('unlatched-proxy', 8080), 2); print('proxy')\n"
    )
    gateway = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    port = int(url.rpartition(":")[2])
    with AutomaticBrowser(run_id, port, CANARY) as visitor:
        output = docker("exec", visitor.name, "python3", "-c", script, gateway, "22")
    assert output == "proxy"


@pytest.mark.docker
def test_ctrl_c_while_the_browser_works_cleans_up(state_dir):
    process = subprocess.Popen(
        [sys.executable, "-u", "-m", "unlatched.cli", str(TIGHT), "--yes"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    run = eventually(lambda: [p.name for p in state_dir.glob("*")])[0]
    try:
        name = f"unlatched-{run}-browser"
        eventually(lambda: docker("ps", "-q", "--filter", f"name={name}"))
        time.sleep(1)
        process.send_signal(signal.SIGINT)
        assert process.wait(40) == 2
        assert docker_objects(run) == []
        assert list(state_dir.iterdir()) == []
    finally:
        process.kill()
        sandbox.cleanup(run)
