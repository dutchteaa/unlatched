"""Whatever happens during a run, everything that it started has to go away again."""

import contextlib
import json
import os
import re
import signal
import subprocess
import sys
from types import SimpleNamespace

import pytest
from conftest import TINY, FakePerson, docker_objects, eventually

from unlatched import run, sandbox
from unlatched.cli import _stoppable
from unlatched.compose import ComposeError, RealAddress, one_line
from unlatched.record import BEFORE_LOGIN, LOGGED_IN, Exchange
from unlatched.replay import before_login
from unlatched.run import Options, Recording, run_app
from unlatched.sandbox import Parsed, SandboxError

UNLATCHED = [sys.executable, "-m", "unlatched.cli"]


class Fails(FakePerson):
    """A person whose terminal fails once, at this message, or from then on."""

    def __init__(self, moment, error, forever):
        super().__init__(interactive=False)
        self.moment, self.error, self.forever, self.shown = moment, error, forever, 0

    def show(self, text=""):
        self.shown += 1
        if self.shown == self.moment or (self.forever and self.shown > self.moment):
            raise self.error
        super().show(text)


def parts(own):
    return SimpleNamespace(own=own, link=lambda host: f"http://{host}")


@pytest.fixture
def docker_calls(monkeypatch, tmp_path):
    """A run without Docker. Remembers when it makes and removes something."""
    calls = []
    project = {"services": {"web": {"image": "a", "ports": [{"published": "80", "target": 80}]}}}
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 1000, raising=False)
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 5000 10.0.0.1 22")
    monkeypatch.setenv("LOGNAME", "me")
    monkeypatch.setattr(sandbox, "parse_compose", lambda *args: Parsed(project))
    monkeypatch.setattr(sandbox, "create_run_dir", lambda run_id: calls.append("made"))
    monkeypatch.setattr(sandbox, "cleanup", lambda run_id: calls.append("removed"))
    for step in ("check_isolation", "start", "wait_until_ready"):
        monkeypatch.setattr(sandbox, step, lambda *args, **_: None)
    monkeypatch.setattr(
        sandbox,
        "pull_images",
        lambda images, tell=None: tell and tell(f"Downloading {run.automatic.IMAGE}..."),
    )
    monkeypatch.setattr(sandbox, "has_image", lambda image: False)
    monkeypatch.setattr(sandbox, "proxy_runs", lambda run_id: True)
    monkeypatch.setattr(sandbox, "let_people_in", lambda *args: True)
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **options: "a log")
    monkeypatch.setattr(sandbox, "app_containers", lambda run_id: [])
    monkeypatch.setattr(sandbox, "crashed_services", lambda *args: [])
    monkeypatch.setattr(run.automatic, "download_packages", lambda: None)
    monkeypatch.setattr(run, "ignore_signals", lambda: None)
    monkeypatch.setattr(run, "Parts", lambda *args, **_: parts("localhost:3000"))

    def test(person, *_, **__):
        def use_it(*_):
            person.show("the report")
            return "report"

        return SimpleNamespace(run=use_it)

    monkeypatch.setattr(run, "_Test", test)
    return calls


def fails(*args):
    raise SandboxError("it did not start")


@pytest.mark.parametrize("forever", [True, False])
@pytest.mark.parametrize("error", [BrokenPipeError(), OSError(28, "full"), KeyboardInterrupt()])
@pytest.mark.parametrize("own", ["localhost:3000", None])
@pytest.mark.parametrize(("keep", "starts"), [(False, True), (True, True), (False, False)])
def test_no_message_that_fails_can_stop_the_cleanup(
    docker_calls, monkeypatch, keep, starts, own, error, forever
):
    monkeypatch.setattr(run, "Parts", lambda *args, **_: parts(own))
    if not starts:
        monkeypatch.setattr(sandbox, "start", fails)
    moment, failed_after_start = 0, 0
    while True:
        moment += 1
        docker_calls.clear()
        person = Fails(moment, error, forever)
        try:
            with contextlib.suppress(SandboxError):
                run_app(TINY, person, Options(keep=keep))
        except type(error):
            if "made" in docker_calls:
                failed_after_start += 1
                assert docker_calls == ["made", "removed"], f"message {moment}"
        if person.shown < moment:
            break  # it had no more messages
    assert failed_after_start >= 5
    # Without a problem, --keep still keeps it.
    assert docker_calls == (["made"] if keep else ["made", "removed"])


def test_ctrl_c_right_before_the_cleanup_does_not_stop_it(docker_calls, monkeypatch):
    # From the first Ctrl+C on, the others are ignored. But that first one can come at any moment.
    def interrupted(run_id):
        docker_calls.append("removed")
        if docker_calls.count("removed") == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(sandbox, "cleanup", interrupted)
    assert run_app(TINY, FakePerson(interactive=False)) == "report"
    assert docker_calls == ["made", "removed", "removed"]


def docker_is_busy(*args):
    raise SandboxError("Docker is busy")


@pytest.mark.parametrize("runs", [lambda run_id: False, docker_is_busy])
def test_a_sandbox_that_nobody_can_open_is_not_kept(docker_calls, monkeypatch, runs):
    # Only the proxy leads to the app, so without it no command from the report works.
    monkeypatch.setattr(sandbox, "proxy_runs", runs)
    person = FakePerson(interactive=False)
    assert run_app(TINY, person, Options(keep=True)) == "report"
    assert docker_calls == ["made", "removed"]
    assert "keeps running" not in person.screen
    assert "can't be opened anymore" in person.screen


@pytest.mark.parametrize(("manual", "only_browser"), [(True, ""), (False, "1")])
@pytest.mark.parametrize("keep", [True, False])
def test_people_can_only_use_the_sandbox_when_it_is_their_turn(
    docker_calls, monkeypatch, manual, only_browser, keep
):
    settings, let_in = [], []
    monkeypatch.setattr(
        sandbox,
        "start",
        lambda run_id, compose, copies: settings.append(
            compose["services"]["unlatched-proxy"]["environment"]["UNLATCHED_ONLY_BROWSER"]
        ),
    )
    monkeypatch.setattr(sandbox, "let_people_in", lambda *args: let_in.append(args) or True)
    person = FakePerson(interactive=False)
    run_app(TINY, person, Options(manual=manual, keep=keep))
    assert settings == [only_browser]
    # After the test, because the commands in the report have to work.
    assert len(let_in) == keep
    assert ("keeps running" in person.screen) == keep


def test_a_sandbox_that_lets_nobody_in_is_not_kept(docker_calls, monkeypatch):
    monkeypatch.setattr(sandbox, "let_people_in", lambda *args: False)
    person = FakePerson(interactive=False)
    assert run_app(TINY, person, Options(keep=True)) == "report"
    assert docker_calls == ["made", "removed"]
    assert "keeps running" not in person.screen


def test_an_error_of_the_proxy_only_counts_if_our_own_one_runs(monkeypatch):
    # Another program can take its port and copy that error. So a run has to ask Docker.
    monkeypatch.setattr(sandbox, "secret", lambda run_id: "s3cret")
    monkeypatch.setattr(run, "find_own_address", lambda *args: None)
    asked, runs = [], True
    monkeypatch.setattr(sandbox, "proxy_runs", lambda run_id: asked.append(run_id) or runs)
    replayer = run.Parts("0123456789ab", 4000, {"services": PORTS}, ("app", 3000), "").replayer
    replayer.check_proxy()
    runs = False
    with pytest.raises(SandboxError, match="proxy of the sandbox stopped"):
        replayer.check_proxy()
    assert asked == ["0123456789ab"] * 2


@pytest.mark.parametrize(
    ("proxy_runs", "interactive", "login"),
    [
        (True, False, None),
        (True, False, ("me", "wrong")),
        (False, False, None),
        (False, True, None),
    ],
)
def test_the_advice_after_a_failed_login_fits_the_reason(
    monkeypatch, proxy_runs, interactive, login
):
    class Browser(contextlib.nullcontext):
        def __init__(self, *args, **values):
            super().__init__(self)

    def use_the_app(self):
        raise run.CannotEnter("could not create an account or log in")

    saved = []
    monkeypatch.setattr(run, "AutomaticBrowser", Browser)
    monkeypatch.setattr(run.ByBrowser, "use_the_app", use_the_app)
    monkeypatch.setattr(run._Test, "explain_crashes", lambda self: [])
    monkeypatch.setattr(run._Test, "save_help", lambda self, *_: saved.append(True))
    replayer = run.Replayer("http://127.0.0.1:9", "s3cret", proxy_runs=lambda: proxy_runs)
    parts = SimpleNamespace(own=None, places={}, container_ports={}, replayer=replayer)
    person = FakePerson(interactive=interactive)
    test = run._Test(
        person, "0123456789ab", 4000, "canary", Options(login=login), [], [], {}, parts
    )
    with contextlib.ExitStack() as stack, pytest.raises(SandboxError) as error:
        test.get_in(stack)
    # A login, another browser or our help is only good advice if the proxy still runs.
    assert ("--manual" in str(error.value)) == proxy_runs
    # Someone who already passed a login doesn't have to hear that they can.
    assert ("--user" in str(error.value)) == (proxy_runs and not login)
    assert ("proxy of the sandbox stopped" in str(error.value)) != proxy_runs
    assert "do it yourself" not in person.screen
    assert bool(saved) == proxy_runs


# --- A real terminal --------------------------------------------------------


def read_until(source, text):
    output = ""
    while text not in output:
        part = os.read(source, 1000).decode(errors="replace")
        assert part, f"ended early:\n{output}"
        output += part


def test_the_other_browser_is_never_a_part_of_the_account(state_dir, monkeypatch):
    def seen(path, browser, started):
        return Exchange(started, "GET", path, [("User-Agent", browser)], 200)

    recording = Recording("0123456789ab")
    recording.start(BEFORE_LOGIN)
    recording.start(LOGGED_IN, "account 1")
    now = recording.phases[-1].started
    login = seen("/login", "Firefox", now + 2)
    # The first browser goes on, and its session can change. The other one can go on after us too.
    requests = [seen("/", "Chrome", now + 1), login, seen("/news", "Chrome", now + 3)]
    requests.append(seen("/later", "Firefox", now + 9))
    monkeypatch.setattr("unlatched.run.load_recording", lambda file: requests)
    recording.other_browser(now + 1.5, now + 5, {"Chrome"}, [])
    # Nobody saw another one. So this can be a new window of the first, without the login.
    assert [e.path for e in recording.current()] == ["/"]
    recording.other_browser(now + 1.5, now + 1.5, {"Chrome"}, [login])
    found = [([e.path for e in group], p.account) for p, group in recording.split().items()]
    assert found == [([], None), (["/", "/news"], "account 1"), (["/login"], None)]
    assert [e.path for e in recording.current()] == ["/", "/news"]
    assert [e.path for e in before_login(recording.split())] == ["/login"]


@pytest.mark.docker
@pytest.mark.parametrize("moment", ["Checking that Docker", "Starting the app", "Press Enter when"])
@pytest.mark.parametrize("kind", ["terminal", "pipe"])
def test_a_terminal_that_closes_leaves_nothing_behind(state_dir, kind, moment):
    # Without a word in between: a lost connection closes the terminal just like this.
    ours, theirs = os.openpty()
    screen, write_end = (ours, theirs) if kind == "terminal" else os.pipe()
    process = subprocess.Popen(
        [*UNLATCHED, str(TINY), "--manual"],
        **{"stdin": theirs, "stdout": write_end, "stderr": write_end},
        preexec_fn=lambda: os.login_tty(os.dup(theirs)) if kind == "terminal" else os.setsid(),
    )
    os.close(theirs)
    if kind == "pipe":
        os.close(write_end)
    run_id = None
    try:
        os.write(ours, b"y\n\n")  # continue, and accept the suggested address
        run_id = eventually(lambda: [p.name for p in state_dir.glob("*")])[0]
        read_until(screen, moment)
        os.close(screen)
        if kind == "pipe":
            os.write(ours, b"\n" * 10)  # nobody reads it anymore, but the person goes on
        assert process.wait(90) != 0
        assert docker_objects(run_id) == []
        assert list(state_dir.iterdir()) == []
    finally:
        process.kill()
        if kind == "pipe":
            os.close(ours)
        if run_id:
            sandbox.cleanup(run_id)


@pytest.mark.parametrize("starts", [True, False])
def test_a_cleanup_that_fails_does_not_hide_a_finished_report(docker_calls, monkeypatch, starts):
    def cleanup(run_id):
        raise SandboxError("Docker is busy")

    monkeypatch.setattr(sandbox, "cleanup", cleanup)
    person = FakePerson(interactive=False)
    if starts:
        assert run_app(TINY, person) == "report"
        assert "Could not remove everything: Docker is busy" in person.screen
        assert "unlatched clean " in person.screen
    else:
        monkeypatch.setattr(sandbox, "start", fails)
        with pytest.raises(SandboxError):
            run_app(TINY, person)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not have these signals")
@pytest.mark.parametrize("name", ["SIGINT", "SIGTERM", "SIGHUP", "SIGQUIT"])
def test_every_way_to_stop_from_the_keyboard_cleans_up_first(name):
    with pytest.raises(KeyboardInterrupt), _stoppable():
        os.kill(os.getpid(), getattr(signal, name))


def test_a_setting_is_shown_on_one_line_but_keeps_its_real_name():
    name = "APP_URL\n  web  OTHER"
    addresses = [RealAddress("web", name, "https://cloud.example.com", "http://127.0.0.1:4000")]
    person = FakePerson()
    run._show_replacements(person, addresses)
    assert run._ask_replacements(person, addresses) == {("web", name): "http://127.0.0.1:4000"}
    assert person.screen.count("  web  APP_URL web OTHER") == 2
    assert name not in person.screen


@pytest.mark.parametrize(
    "text, shown",
    [("a\n  b\tc", "a b c"), ("a\x1b[31mb\x07", "a[31mb"), ("pay\u200bpal\u202e", "paypal")],
)
def test_text_is_on_one_line_everywhere(text, shown):
    from unlatched import compose, help, report

    assert one_line(text) == shown
    assert help.one_line is report.one_line is compose.one_line


PORTS = {
    "app": {"ports": [{"published": "3000", "target": 3000}]},
    "front": {"ports": [{"published": "443", "target": 443}]},
}


def test_a_script_gets_the_only_port_with_plain_http():
    person = FakePerson(interactive=False)
    assert run._choose_entry(person, {"services": PORTS}, Options()) == ("app", 3000)
    # It can be the wrong one, so say what the others are.
    assert "front on port 443" in person.screen and "--service" in person.screen
    two = {**PORTS, "admin": {"ports": [{"published": "8080", "target": 8080}]}}
    with pytest.raises(ComposeError, match="Can't tell which part"):
        run._choose_entry(person, {"services": two}, Options())


@pytest.mark.parametrize("interactive", [True, False])
def test_the_only_part_is_named_if_the_file_has_no_port(interactive):
    one = {"services": {"app": {}}}
    with pytest.raises(ComposeError) as caught:
        run._choose_entry(FakePerson(interactive=interactive), one, Options())
    said = str(caught.value)
    assert "`app`" in said and "--port" in said and "guide" in said
    assert not re.search(r"\d", said)  # never guess a port
    # The advice has to work.
    assert run._choose_entry(FakePerson(), one, Options(port=8000)) == ("app", 8000)
    # With more parts, we don't know which one it is.
    with pytest.raises(ComposeError, match="Can't tell which part") as caught:
        run._choose_entry(FakePerson(), {"services": {"app": {}, "db": {}}}, Options())
    assert "`app`" not in str(caught.value)


def test_a_person_still_chooses_if_the_app_can_be_the_one_with_https():
    person = FakePerson(answers=["2"])
    assert run._choose_entry(person, {"services": PORTS}, Options()) == ("front", 443)


def test_the_last_messages_need_no_answer_from_the_app(monkeypatch):
    # With --keep, they come after the report. An error there would lose it.
    monkeypatch.setattr(sandbox, "secret", lambda run_id: "s3cret")
    monkeypatch.setattr(run, "find_own_address", lambda *args: "localhost:3000")
    parts = run.Parts("0123456789ab", 4000, {"services": PORTS}, ("app", 3000), "")
    answer = SimpleNamespace(header=lambda name: "1")
    monkeypatch.setattr(parts.replayer, "get", lambda *args: answer)
    assert "localhost:3000" in parts.https()
    parts.replayer.limit.stop("the proxy stopped")
    parts.replayer.limit.error = SandboxError("gone")
    monkeypatch.undo()
    assert parts.link("localhost:3000") == "https://localhost:3000"


def test_changes_intro_and_also_different_heading(tmp_path):
    from unlatched.compose import Change, FileCopy, Sandbox

    normal = [Change("web", "ports", "not published")]
    warning = [Change("web", "env_file", "not read: .env", warning=True)]
    copy = FileCopy(tmp_path / "config.json", tmp_path / "copy", (1, 1))

    # Without copied files and without warnings: "Your own files" stays, no "Also different".
    person = FakePerson()
    run._show_changes(person, Sandbox({}, changes=normal), Parsed({}), Options())
    assert "Your own files, volumes and" in person.screen
    assert "Also different:" not in person.screen
    assert "ports: not published" in person.screen

    # With a copied file: warn to check copied files instead of claiming no files are used.
    person = FakePerson()
    run._show_changes(person, Sandbox({}, changes=normal, copies=[copy]), Parsed({}), Options())
    assert "Your own files" not in person.screen
    assert "passwords or keys" in person.screen
    assert "Also different:" not in person.screen

    # With an earlier group (warning or host_power): "Also different:" does appear.
    person = FakePerson()
    run._show_changes(person, Sandbox({}, changes=warning + normal), Parsed({}), Options())
    assert "Can change how the app behaves:" in person.screen
    assert "Also different:" in person.screen


@pytest.mark.parametrize("linked", ["file", "folder", "nothing"])
def test_a_link_to_another_compose_file_is_shown_before_the_start(
    docker_calls, tmp_path, monkeypatch, linked
):
    # A folder that someone shares can have a link to the compose file of a live app.
    live = tmp_path / "live" / "docker-compose.yml"
    live.parent.mkdir()
    live.write_text("services: {}")
    (tmp_path / "app").symlink_to("live")
    (tmp_path / "one.yml").symlink_to(live)
    path = {"file": tmp_path / "one.yml", "folder": tmp_path / "app" / live.name, "nothing": live}
    project = {"name": "app", "services": {"web": {"image": "a", "expose": ["80"]}}}
    monkeypatch.setattr(sandbox, "parse_compose", lambda *_: Parsed(project))
    person = FakePerson(agree=False)
    with pytest.raises(KeyboardInterrupt):
        run_app(path[linked], person)
    assert (f"link: this file is really {live}" in person.screen) == (linked != "nothing")


@pytest.mark.parametrize(
    ("request_", "saved"),
    [
        ({"method": "GET", "status": 200, "canary_received": True}, True),
        # An app can refuse a form, or show what we sent on its error page.
        ({"method": "POST", "status": 400, "canary_sent": True}, False),
        ({"method": "POST", "status": 200, "canary_sent": True, "canary_received": True}, False),
        ({"method": "GET", "status": 404, "canary_sent": True, "canary_received": True}, False),
        ({"method": "GET", "status": 302, "canary_sent": True, "canary_received": True}, False),
        ({"method": "GET", "status": None, "canary_received": True}, False),
    ],
)
def test_our_text_is_only_saved_if_the_app_shows_it(request_, saved):
    exchange = Exchange(started=0.0, path="/notes", **request_)
    assert run._is_saved([exchange]) == saved


def test_blank_variables_and_env_file_messages(tmp_path, monkeypatch):
    from unlatched.compose import Change, Sandbox

    normal = [Change("web", "ports", "not published")]
    env_change = [Change("web", "env_file", "not read: .env", warning=True)]

    # Blank variables without env_file name "these variables".
    person = FakePerson()
    run._show_changes(
        person, Sandbox({}, changes=normal), Parsed({}, blank_variables=["API_SECRET"]), Options()
    )
    assert "Variables without a value: API_SECRET" in person.screen
    assert "If the app needs these variables," in person.screen
    assert "those settings" not in person.screen
    assert "--env-file" in person.screen
    assert "Using test values from" not in person.screen

    # env_file alone names "the values of its env_file".
    person = FakePerson()
    run._show_changes(person, Sandbox({}, changes=env_change + normal), Parsed({}), Options())
    assert "If the app needs the values of its env_file," in person.screen

    # Both together name both explicitly.
    person = FakePerson()
    run._show_changes(
        person,
        Sandbox({}, changes=env_change + normal),
        Parsed({}, blank_variables=["API_SECRET"]),
        Options(),
    )
    assert "If the app needs the values of its env_file or these variables," in person.screen

    # When --env-file is given and nothing is blank, confirm it and omit the tip.
    test_env = tmp_path / "test.env"
    person = FakePerson()
    run._show_changes(
        person, Sandbox({}, changes=env_change + normal), Parsed({}), Options(env_file=test_env)
    )
    assert f"Using test values from: {test_env}" in person.screen
    assert "pass test values with" not in person.screen

    # If startup fails with blank variables and no other warning, state it as a fact, not a cause.
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "db: connection refused")
    person = FakePerson()
    run._explain_failure(person, "0123456789ab", normal, blank_variables=["TZ"])
    assert "Likely cause" not in person.screen
    assert "These variables have no value: TZ." in person.screen
    assert "--env-file" in person.screen

    # Whole-word match only: PORT is not in IMPORT, DB is not in DBG.
    for var, log in (("PORT", "cannot IMPORT module foo"), ("DB", "DBG start / out of memory")):
        monkeypatch.setattr(sandbox, "app_logs", lambda *args, _log=log, **kw: _log)
        person = FakePerson()
        run._explain_failure(person, "0123456789ab", normal, blank_variables=[var])
        assert "Likely cause" not in person.screen
        assert f"These variables have no value: {var}." in person.screen

    # If the log names a blank variable as a whole word, blame it even when another warning exists.
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "ERROR: API_SECRET is empty")
    person = FakePerson()
    run._explain_failure(
        person, "0123456789ab", env_change, blank_variables=["API_SECRET", "OTHER"]
    )
    assert "Likely cause: variables without a value (API_SECRET)" in person.screen
    assert "OTHER" not in person.screen.split("Likely cause:")[1]

    # A line about something else that is wrong is no reason to blame the variable.
    sock = [
        Change("web", "volumes", "/var/run/docker.sock is removed", warning=True, host_power=True)
    ]
    denied = "open /var/run/docker.sock: permission denied"
    for var, log in (
        ("DEBUG", f"[DEBUG] {denied}"),
        ("HOST", f"Listening on HOST 0.0.0.0\n{denied}"),
        ("DEBUG", f"[DEBUG] {denied}\nDEBUG is not set"),  # what the log says goes first
        ("HOST", "Listening on HOST 0.0.0.0\nthe disk is empty"),
        ("DEBUG", "[DEBUG] the cache is empty"),
    ):
        monkeypatch.setattr(sandbox, "app_logs", lambda *args, _log=log, **kw: _log)
        person = FakePerson()
        run._explain_failure(person, "0123456789ab", sock, blank_variables=[var])
        assert "Likely cause: web  volumes: /var/run/docker.sock" in person.screen, log
        assert "variables without a value" not in person.screen, log
    for log in (
        "API_SECRET must be set",
        "missing variable: API_SECRET",
        "no value for API_SECRET",
    ):
        monkeypatch.setattr(sandbox, "app_logs", lambda *args, _log=log, **kw: _log)
        person = FakePerson()
        run._explain_failure(person, "0123456789ab", sock, blank_variables=["API_SECRET"])
        assert "Likely cause: variables without a value (API_SECRET)" in person.screen, log

    # When another cause matches and the log does not name a blank variable, keep that cause.
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "db: connection refused")
    person = FakePerson()
    run._explain_failure(person, "0123456789ab", env_change, blank_variables=["TZ"])
    assert "Likely cause: web  env_file:" in person.screen
    assert "These variables have no value" not in person.screen

    # Without blank variables or warnings, stay silent.
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "something failed")
    person = FakePerson()
    run._explain_failure(person, "0123456789ab", normal, blank_variables=[])
    assert "Likely cause" not in person.screen
    assert "These variables have no value" not in person.screen


# Only some versions of Compose say in front of this which part it is about.
DOCKER_ERROR = (
    "The app did not start:\n"
    " Container unlatched-0123456789ab-{service}-1 Error response from daemon:"
    " runc create failed: error during container init: error mounting"
    ' "/var/lib/docker/volumes/unlatched-0123456789ab_vol2/_data" to rootfs at "{place}": not a'
    " directory: Are you trying to mount a directory onto a file (or vice-versa)?"
)
MOUNTS = [
    ("db", "volumes", "/srv/db is not mounted (it is a folder), /data starts empty"),
    ("db", "volumes", "/srv/a is not mounted (it is larger than 1 MB), /etc/app starts empty"),
    ("web", "volumes", "/srv/b is not mounted (it is larger than 1 MB), /etc/app starts empty"),
    ("web", "volumes", "/srv/c is not mounted (it does not exist), /etc/app.d starts empty"),
]


def refused(service, place, monkeypatch, logs="database: no such file"):
    from unlatched.compose import Change

    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: logs)
    person = FakePerson()
    changes = [Change(*change, warning=True) for change in MOUNTS]
    error = DOCKER_ERROR.format(service=service, place=place)
    run._explain_failure(person, "0123456789ab", changes, error=error, refused_by=[service])
    return person.screen


@pytest.mark.parametrize(
    ("service", "place", "source"),
    [
        ("db", "/etc/app", "/srv/a"),
        ("web", "/etc/app", "/srv/b"),
        ("web", "/etc/app.d", "/srv/c"),
    ],
)
def test_the_mount_that_docker_refuses_is_named(monkeypatch, service, place, source):
    screen = refused(service, place, monkeypatch)
    assert f"Likely cause: {service}  volumes: {source} is not mounted" in screen
    assert screen.count("Likely cause") == 1
    # In the user's own file it can be right, so say what to do about it here.
    assert "copy of your compose file" in screen


def test_a_place_that_we_did_not_change_is_not_named(monkeypatch):
    # Then the log is still the best that we have.
    screen = refused("web", "/etc/other", monkeypatch)
    assert "Likely cause: db  volumes: /srv/db" in screen
    assert "copy of your compose file" not in screen


def test_a_failed_start_explains_the_error_of_docker(docker_calls, monkeypatch):
    seen = []
    monkeypatch.setattr(sandbox, "start", fails)
    monkeypatch.setattr(run, "_explain_failure", lambda *args, **kw: seen.append(kw["error"]))
    with pytest.raises(SandboxError):
        run_app(TINY, FakePerson(interactive=False))
    assert seen == ["it did not start"]


def test_a_part_that_others_wait_for_can_run_for_a_moment(monkeypatch):
    # Between two tries, Docker says that it runs. Then the user would not hear that it stopped.
    def container(name, status, restarts):
        state = {"Status": status, "ExitCode": 0}
        labels = {"com.docker.compose.service": name}
        return {"RestartCount": restarts, "State": state, "Config": {"Labels": labels}}

    found = [container("web", "created", 0), container("db", "running", 2)]
    found.append(container("worker", "running", 2))
    monkeypatch.setattr(sandbox, "app_containers", lambda run_id: [("a", "web")])
    monkeypatch.setattr(sandbox, "docker", lambda *args: json.dumps(found))
    assert sandbox.crashed_services("0123456789ab") == []
    assert sandbox.crashed_services("0123456789ab", "web") == []
    assert sandbox.crashed_services("0123456789ab", "web", "db") == ["db"]


def part(name, status, restarts=0, code=0, health=None, error=""):
    """Return what Docker says about a container."""
    state = {"Status": status, "ExitCode": code, "Error": error}
    if health:
        state["Health"] = {"Status": health}
    labels = {"com.docker.compose.service": name}
    return {"RestartCount": restarts, "State": state, "Config": {"Labels": labels}}


HEALTHY, DONE = "service_healthy", "service_completed_successfully"


@pytest.mark.parametrize(
    ("db", "others", "expected"),
    [
        # What Docker says a moment after Compose gave up. It depends on that moment.
        (part("db", "restarting", 3, 1, "unhealthy"), [], ["db"]),
        (part("db", "running", 2, 0, "starting"), [], ["db"]),
        (part("db", "exited", 0, 1, "unhealthy"), [], ["db"]),
        (part("db", "exited", 0, 0, "unhealthy"), [], ["db"]),
        # It stopped once and works now, or it never stopped.
        (part("db", "running", 1, 0, "healthy"), [], []),
        (part("db", "running", 0, 0, "unhealthy"), [], []),
        # Compose gave up for another reason: Docker refused a part, or a preparation failed.
        (part("db", "running", 1, 0, "starting"), [part("x", "created", error="no user")], []),
        (part("db", "running", 1, 0, "starting"), [part("prepare", "exited", code=1)], []),
        (part("db", "running", 1, 0, "starting"), [part("prepare", "exited")], ["db"]),
    ],
)
def test_the_part_that_compose_gave_up_on(monkeypatch, db, others, expected):
    waits = {"db": {"condition": HEALTHY, "required": True}, "prepare": {"condition": DONE}}
    services = {"web": {"depends_on": waits}, "db": {}, "prepare": {}, "x": {}}

    def found(web, services=services):
        monkeypatch.setattr(sandbox, "app_containers", lambda run_id: [("a", "web")])
        monkeypatch.setattr(sandbox, "docker", lambda *args: json.dumps([web, db, *others]))
        return sandbox.gave_up_on("0123456789ab", services)

    assert found(part("web", "created")) == expected
    # If the other part did start, or can do without this one, nobody waited for it.
    assert found(part("web", "running")) == []
    for config in ({"condition": HEALTHY, "required": False}, {"condition": "service_started"}):
        assert found(part("web", "created"), {"web": {"depends_on": {"db": config}}}) == []


def test_docker_knows_which_part_it_refused(monkeypatch):
    found = [part("api", "created"), part("web", "created", code=127, error="error mounting")]
    monkeypatch.setattr(sandbox, "app_containers", lambda run_id: [("a", "web")])
    monkeypatch.setattr(sandbox, "docker", lambda *args: json.dumps(found))
    assert sandbox.refused_services("0123456789ab") == ["web"]


ID = "3d75be0d33c1766fa71ebe84b9fce260b70d5c5e15046bdad8571911fd2683ca"


@pytest.mark.parametrize(
    "folder",
    [
        f"/var/lib/docker/rootfs/overlayfs/{ID}",
        f"/var/lib/docker/overlay2/{ID}/merged",
        f"/mnt/my disk/docker/100000.100000/overlay2/{ID}/merged",
        f"/var/lib/docker/fuse-overlayfs/{ID}/merged",
        f"/var/lib/docker/vfs/dir/{ID}",
        f"/var/lib/docker/btrfs/subvolumes/{ID}",
    ],
)
@pytest.mark.parametrize("place", ["/etc/app", "/etc/app.d", "/merged/my app"])
def test_an_older_docker_refuses_a_mount_before_there_is_a_container(folder, place):
    # Up to at least 29.4, Docker first copies what the image has in that place to our volume.
    from unlatched.compose import Change

    what = f"is not mounted (it is a folder), {place} starts empty"
    changes = [Change(name, "volumes", f"/srv/{name} {what}") for name in ("api", "web")]
    error = f"Error response from daemon: source {folder}{place} is not directory"
    assert sandbox.refused_mount(error, changes, ["web"]) == changes[1]
    # A wrong name is worse than none.
    for refused_by in ([], ["db"]):
        assert sandbox.refused_mount(error, changes, refused_by) is None
    assert sandbox.refused_mount(error.replace(place, "/etc"), changes, ["web"]) is None


def test_a_part_without_a_container_can_only_be_known_from_compose(monkeypatch):
    monkeypatch.setattr(sandbox, "app_containers", lambda run_id: [])
    before = " Container unlatched-0123456789ab-api-1 Creating\n"
    said = "Error response from daemon: source /x is not directory"
    line = f" Container unlatched-0123456789ab-my-web-1 {said}\n"
    assert sandbox.refused_services("0123456789ab", f"{before}{line}{said}") == ["my-web"]
    assert sandbox.refused_services("0123456789ab", f"{before}{said}") == []


def test_a_mount_of_an_unknown_part_is_no_likely_cause(monkeypatch):
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "")
    from unlatched.compose import Change

    changes = [Change(*change, warning=True) for change in MOUNTS]
    person = FakePerson()
    error = f"Error response from daemon: source /d/overlayfs/{ID}/etc/app is not directory"
    run._explain_failure(person, "0123456789ab", changes, error=error)
    assert "Docker refused to start it: source" in person.screen
    assert "Likely cause" not in person.screen


def test_a_failed_start_looks_at_the_part_that_others_wait_for(docker_calls, monkeypatch):
    asked = []
    monkeypatch.setattr(sandbox, "start", fails)
    monkeypatch.setattr(sandbox, "gave_up_on", lambda run_id, services: ["db"])
    monkeypatch.setattr(sandbox, "crashed_services", lambda _, *names: asked.extend(names) or [])
    with pytest.raises(SandboxError):
        run_app(TINY, FakePerson(interactive=False))
    assert asked == ["web", "db"]


def test_an_app_without_restart_is_not_touched(docker_calls, monkeypatch):
    stopped = []
    monkeypatch.setattr(sandbox, "stop_restarts", lambda run_id: stopped.append(run_id))
    run_app(TINY, FakePerson())
    assert stopped == []
    web = {"image": "a", "ports": [{"published": "80", "target": 80}], "restart": "always"}
    monkeypatch.setattr(sandbox, "parse_compose", lambda *_: Parsed({"services": {"web": web}}))
    run_app(TINY, FakePerson())
    assert len(stopped) == 1


def values_missing(changes=("env_file",), blank=(), env_file=None):
    from unlatched.compose import Change

    options = Options(env_file=env_file)
    test = run._Test(
        *(FakePerson(), "0123456789ab", 4000, "", options, [], [], {}, None), blank_variables=blank
    )
    test.changes = [Change("web", key, "not read: .env", warning=True) for key in changes]
    return test.missing_values()


def test_an_app_that_only_gives_errors_can_miss_its_settings():
    for text in (values_missing(), values_missing(changes=(), blank=["API_SECRET"])):
        assert "can be the cause" in text
        assert "one NAME=value per line" in text and "--env-file" in text
        assert "real" in text  # never their own ones
    assert "API_SECRET" in values_missing(blank=["API_SECRET"])
    # With test values, or if nothing is missing, this is no advice.
    assert values_missing(env_file="test.env") == values_missing(changes=("ports",)) == ""


@pytest.mark.parametrize("interactive", [True, False])
@pytest.mark.parametrize("why", [run.ONLY_ERRORS, "the start page did not open", "bad login"])
def test_the_advice_starts_with_the_settings_that_the_app_misses(monkeypatch, why, interactive):
    class Browser(contextlib.nullcontext):
        def __init__(self, *args, **values):
            super().__init__(self)

        def remove(self):
            pass

    def use_the_app(self):
        raise run.CannotEnter(why)

    monkeypatch.setattr(run, "AutomaticBrowser", Browser)
    monkeypatch.setattr(run.ByBrowser, "use_the_app", use_the_app)
    monkeypatch.setattr(run, "find_setup_code", lambda run_id: SimpleNamespace(code=""))
    monkeypatch.setattr(run, "ByHand", lambda *args: SimpleNamespace(use_the_app=lambda: None))
    monkeypatch.setattr(run._Test, "explain_crashes", lambda self: [])
    monkeypatch.setattr(run._Test, "save_help", lambda self, *_: None)
    monkeypatch.setattr(run._Test, "missing_values", lambda self: "Your values are missing.")
    monkeypatch.setattr(sandbox, "let_people_in", lambda *args: True)
    replayer = run.Replayer("http://127.0.0.1:9", "s3cret", proxy_runs=lambda: True)
    parts = SimpleNamespace(
        own=None, places={}, container_ports={}, replayer=replayer, way_out=lambda: None
    )
    parts.entry = ("web", 80)
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "a log")
    person = FakePerson(interactive=interactive)
    test = run._Test(person, "0123456789ab", 4000, "canary", Options(), [], [], {}, parts)
    with contextlib.ExitStack() as stack:
        if interactive:
            test.get_in(stack)
            said = person.screen
        else:
            with pytest.raises(SandboxError) as error:
                test.get_in(stack)
            said = str(error.value)
    # A login that doesn't work has nothing to do with those.
    assert ("Your values are missing." in said) == (why != "bad login")
    if why == run.ONLY_ERRORS:
        assert said.index("Your values") < said.index("start")


EVERY_PAGE = f"{run.EVERY_PAGE_FAILED}: 400"


@pytest.mark.parametrize(
    ("why", "explained", "shown"),
    [
        (EVERY_PAGE, [], True),
        (run.ONLY_ERRORS, [], True),
        (EVERY_PAGE, ["web"], False),  # it stopped, so its log is on the screen already
        (run.NO_LOGIN, [], False),
        (run.CAPTCHA, [], False),
    ],
)
@pytest.mark.parametrize("interactive", [True, False])
def test_the_log_is_shown_if_every_page_gives_an_error(
    monkeypatch, why, explained, shown, interactive
):
    class Browser(contextlib.nullcontext):
        def __init__(self, *args, **values):
            super().__init__(self)

        def remove(self):
            pass

    def use_the_app(self):
        raise run.CannotEnter(why)

    logs = {"web": "Invalid host: 127.0.0.1", "db": "ready"}
    monkeypatch.setattr(run, "AutomaticBrowser", Browser)
    monkeypatch.setattr(run.ByBrowser, "use_the_app", use_the_app)
    monkeypatch.setattr(run, "find_setup_code", lambda run_id: SimpleNamespace(code=""))
    monkeypatch.setattr(run, "ByHand", lambda *args: SimpleNamespace(use_the_app=lambda: None))
    monkeypatch.setattr(run._Test, "explain_crashes", lambda self: [])
    monkeypatch.setattr(run._Test, "save_help", lambda self, *_: None)
    monkeypatch.setattr(sandbox, "let_people_in", lambda *args: True)
    monkeypatch.setattr(sandbox, "app_logs", lambda run_id, only: "".join(logs[n] for n in only))
    replayer = run.Replayer("http://127.0.0.1:9", "s3cret", proxy_runs=lambda: True)
    parts = SimpleNamespace(own=None, places={}, container_ports={}, replayer=replayer)
    parts.way_out, parts.entry = lambda: None, ("web", 80)
    person = FakePerson(interactive=interactive)
    test = run._Test(person, "0123456789ab", 4000, "canary", Options(), [], [], {}, parts)
    test.explained = explained
    with contextlib.ExitStack() as stack:
        with contextlib.nullcontext() if interactive else pytest.raises(SandboxError):
            test.get_in(stack)
    assert (logs["web"] in person.screen) == shown
    assert logs["db"] not in person.screen


@pytest.mark.parametrize("no_login", [True, False])
def test_the_user_gets_a_new_test_text_if_a_visitor_saved_the_old_one(monkeypatch, no_login):
    def use_the_app(self):
        raise run.CannotEnter(run.NO_LOGIN, no_login=no_login)

    browser = type("Browser", (contextlib.nullcontext,), {"remove": lambda self: None, "steps": []})
    monkeypatch.setattr(run, "AutomaticBrowser", lambda *args, **values: browser())
    monkeypatch.setattr(run.ByBrowser, "use_the_app", use_the_app)
    monkeypatch.setattr(run.ByHand, "use_the_app", lambda self: None)
    monkeypatch.setattr(run, "find_setup_code", lambda run_id: SimpleNamespace(code=""))
    monkeypatch.setattr(run._Test, "explain_crashes", lambda self: [])
    let_in = []
    monkeypatch.setattr(sandbox, "let_people_in", lambda *args: let_in.append(args) or True)
    replayer = run.Replayer("http://127.0.0.1:9", "s3cret", proxy_runs=lambda: True)
    parts = SimpleNamespace(own=None, places={}, container_ports={}, replayer=replayer)
    parts.way_out, parts.entry = lambda: None, ("web", 80)
    test = run._Test(FakePerson(), "0123456789ab", 4000, "old text", Options(), [], [], {}, parts)
    with contextlib.ExitStack() as stack:
        visitor = test.get_in(stack)
    assert (test.canary != "old text") == no_login
    # The user, the proxy and the checks all have the same one.
    assert visitor.canary == test.canary
    new_text = [test.canary] if no_login else []
    assert let_in == [("0123456789ab", 4000, *new_text)]


def test_the_advice_after_an_error_on_every_page_is_about_the_address():
    for lines in run._advice_for(EVERY_PAGE):
        text = " ".join([lines] if isinstance(lines, str) else lines)
        assert "127.0.0.1" in text and "setting" in text
        assert "--user" not in text


def test_an_env_file_as_the_likely_cause_comes_with_what_to_do(monkeypatch):
    from unlatched.compose import Change

    change = Change("web", "env_file", "not read: .env", warning=True)
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "DB_PASS is not set")
    person = FakePerson()
    run._explain_failure(person, "0123456789ab", [change])
    assert "--env-file" in person.screen.split("Likely cause: web  env_file")[1]


def test_an_env_file_is_named_next_to_another_likely_cause(monkeypatch):
    from unlatched.compose import Change

    changes = [
        Change("db", "volumes", "/srv/db is not mounted (it is a folder)", warning=True),
        Change("web", "env_file", "not read: .env", warning=True),
    ]
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "something failed")
    person = FakePerson()
    run._explain_failure(person, "0123456789ab", changes)
    after = person.screen.split("Likely cause: db  volumes")[1]
    assert "env_file" in after and "--env-file" in after


def stopped_with(monkeypatch, logs, changes, stopped, **values):
    """Return what we say if these parts stopped. The logs are for each service."""
    from unlatched.compose import Change

    def app_logs(run_id, only=None):
        return "\n".join(text for name, text in logs.items() if only is None or name in only)

    monkeypatch.setattr(sandbox, "app_logs", app_logs)
    person = FakePerson()
    changes = [Change(*change[:3], warning=True, host_power=len(change) > 3) for change in changes]
    run._explain_failure(person, "0123456789ab", changes, stopped=stopped, **values)
    return person.screen


WEB_VOLUME = ("web", "volumes", "/srv/web is not mounted (it does not exist), /data starts empty")
DB_VOLUME = ("db", "volumes", "/srv/db is not mounted (it does not exist), /db starts empty")
WEB_SOCKET = ("web", "volumes", "/var/run/docker.sock is removed", "power")


def test_only_the_log_of_the_part_that_stopped_tells_the_cause(monkeypatch):
    # Many databases write a harmless "not found" at every start.
    logs = {"web": "the database does not answer yet", "db": "locale: not found"}
    screen = stopped_with(monkeypatch, logs, [WEB_VOLUME, DB_VOLUME], ["web"])
    assert "Likely cause" not in screen
    # But we still show both, because a person can see more in them than we do.
    assert "does not answer yet" in screen and "locale: not found" in screen
    # The same words from the part that stopped do count, and only for its own settings.
    logs["web"] = "/data/settings.json: not found"
    screen = stopped_with(monkeypatch, logs, [DB_VOLUME, WEB_VOLUME], ["web"])
    assert "Likely cause: web  volumes: /srv/web" in screen
    # If nothing stopped, any log can have the reason.
    logs["web"] = "waiting"
    screen = stopped_with(monkeypatch, logs, [DB_VOLUME, WEB_VOLUME], [])
    assert "Likely cause: db  volumes: /srv/db" in screen


def test_a_power_that_we_took_from_the_part_that_stopped_is_still_named(monkeypatch):
    logs = {"web": "cannot connect to the daemon", "db": "ready"}
    screen = stopped_with(monkeypatch, logs, [WEB_VOLUME, WEB_SOCKET], ["web"])
    assert "Likely cause: web  volumes: /var/run/docker.sock" in screen
    assert "Likely cause" not in stopped_with(monkeypatch, logs, [WEB_SOCKET], ["db"])


HOST_NETWORK = ("web", "network_mode", "removed", "power")


def test_an_app_that_lost_the_network_of_the_computer_can_listen_only_to_itself(monkeypatch):
    no_file = {"web": "/data/settings.json: not found"}
    for logs in ({"web": "ready"}, no_file):
        for changes in ([WEB_VOLUME, HOST_NETWORK], [WEB_SOCKET, HOST_NETWORK]):
            screen = stopped_with(monkeypatch, logs, changes, [], silent="web")
            assert "Likely cause: web  network_mode: removed" in screen
            assert "may only listen inside its own container" in screen
            assert "/srv/web" not in screen
    # Not if we don't know that it runs and gives no answer at all.
    screen = stopped_with(monkeypatch, no_file, [WEB_VOLUME, HOST_NETWORK], [])
    assert "Likely cause: web  volumes" in screen and "inside its own container" not in screen


def test_the_network_of_the_computer_is_no_cause_if_something_else_is_clearer(monkeypatch):
    def screen(log, changes, stopped=(), **values):
        logs = {"web": log, "db": "ready"}
        return stopped_with(monkeypatch, logs, changes, stopped, silent="web", **values)

    env_file = ("web", "env_file", "not read: .env")
    assert "Likely cause: web  env_file" in screen("DB_PASS is not set", [env_file, HOST_NETWORK])
    blank = screen("DB_PASS is empty", [HOST_NETWORK], blank_variables=["DB_PASS"])
    assert "Likely cause: variables without a value (DB_PASS)" in blank
    # Something else stopped, or it is about another part, or it was no network of the computer.
    for text in (
        screen("ready", [HOST_NETWORK], stopped=["db"]),
        screen("ready", [("db", *HOST_NETWORK[1:])]),
        screen("ready", [("web", "network_mode", "removed")]),
    ):
        assert "inside its own container" not in text


def test_what_docker_itself_refuses_is_shown_without_a_guess(monkeypatch):
    # The app never ran, so none of our changes is more likely than another.
    error = (
        "The app did not start:\n Container unlatched-0123456789ab-web-1 Starting\n"
        "Error response from daemon: unable to find user uid: no matching entries in passwd file"
    )
    logs, env_file = {"web": "", "db": "ready"}, ("web", "env_file", "not read: .env")
    screen = stopped_with(monkeypatch, logs, [WEB_VOLUME, WEB_SOCKET], [], error=error)
    assert "Docker refused to start it: unable to find user uid: no matching entries" in screen
    assert "Likely cause" not in screen
    # A user such as `${UID}` can be one of these.
    screen = stopped_with(
        monkeypatch, logs, [WEB_VOLUME, env_file], [], error=error, blank_variables=["UID"]
    )
    assert "These variables have no value: UID." in screen
    assert "did not get the values of its env_file" in screen
    # Without such an error, the app ran. Then the first warning is still a hint.
    screen = stopped_with(monkeypatch, logs, [WEB_VOLUME], [], error="The app did not answer.")
    assert "Likely cause: web  volumes" in screen and "refused" not in screen


def test_missing_values_are_still_named_if_the_log_does_not_say_why(monkeypatch):
    logs, env_file = {"web": "stopping"}, ("db", "env_file", "not read: .env")
    screen = stopped_with(monkeypatch, logs, [WEB_VOLUME, env_file], ["web"])
    assert "Likely cause" not in screen
    assert "did not get the values of its env_file" in screen and "--env-file" in screen
    screen = stopped_with(monkeypatch, logs, [env_file], ["web"], has_values=True)
    assert "env_file" not in screen
    screen = stopped_with(monkeypatch, logs, [WEB_VOLUME], ["web"], blank_variables=["TZ"])
    assert "These variables have no value: TZ." in screen
    # A setting of another part doesn't hide what this log says.
    logs["web"] = "API_SECRET must be set, no default found: not found"
    screen = stopped_with(monkeypatch, logs, [DB_VOLUME], ["web"], blank_variables=["API_SECRET"])
    assert "Likely cause: variables without a value (API_SECRET)" in screen


def test_an_env_file_is_no_likely_cause_if_the_user_gave_the_values(monkeypatch):
    # The word "required" is also in many messages that have nothing to do with a setting.
    logs, env_file = {"web": "tool-1.2: required by: app"}, ("web", "env_file", "not read: .env")
    assert "Likely cause: web  env_file" in stopped_with(monkeypatch, logs, [env_file], ["web"])
    for stopped in (["web"], []):
        screen = stopped_with(monkeypatch, logs, [env_file], stopped, has_values=True)
        assert "env_file" not in screen and "Likely cause" not in screen
        assert "required by: app" in screen
    # Something else that fits is still named.
    logs["web"] += ". /data/settings.json: not found"
    screen = stopped_with(monkeypatch, logs, [env_file, WEB_VOLUME], ["web"], has_values=True)
    assert "Likely cause: web  volumes" in screen


def test_a_failed_start_tells_which_part_stopped(docker_calls, monkeypatch):
    seen = []
    monkeypatch.setattr(sandbox, "start", fails)
    monkeypatch.setattr(sandbox, "crashed_services", lambda run_id, main="": ["db", main])
    monkeypatch.setattr(run, "_explain_failure", lambda *args, **kw: seen.append(kw["stopped"]))
    with pytest.raises(SandboxError):
        run_app(TINY, FakePerson(interactive=False))
    assert seen == [["db", "web"]]


def test_the_port_to_choose_is_the_one_inside_the_container():
    with pytest.raises(ComposeError, match="inside the container") as error:
        run._choose_entry(FakePerson(), {"services": {"web": {}}}, Options())
    assert "in your browser" in str(error.value)


def test_a_form_that_sent_nothing_gets_no_advice_about_a_login():
    # It can also be a setup, and then there is no login yet.
    for why in (run.NOTHING_SENT, f"{run.NOTHING_SENT}. Its pages also need another port"):
        for has_login in (True, False):
            script, person = run._advice_for(why, has_login=has_login)
            assert "--manual" in script and "your own browser" in " ".join(person)
            for text in (script, " ".join(person)):
                assert "--user" not in text and "same login" not in text


def test_a_mistake_of_ours_says_so_and_where_to_report_it():
    for has_login in (True, False):
        for lines in run._advice_for("the automatic browser failed: x", has_login=has_login):
            text = " ".join([lines] if isinstance(lines, str) else lines)
            assert "mistake in unlatched" in text
            assert "unlatched-help.md" in text and "issues/new?template=bug.yml" in text
    # Here the app can be too slow or too large, so we don't know that it is a mistake.
    slow = run._advice_for("the automatic browser stopped, because it took too long")
    assert "mistake" not in slow[0]


def test_someone_without_a_login_hears_where_to_find_one():
    for lines in run.DEFAULT_ADVICE:
        text = " ".join([lines] if isinstance(lines, str) else lines)
        assert "documentation" in text and "--user" in text and "--password" in text


def test_someone_with_a_login_of_the_real_app_hears_why_it_does_not_work():
    for has_login in (False, True):
        for lines in run._advice_for("could not create an account or log in", has_login=has_login):
            text = " ".join([lines] if isinstance(lines, str) else lines)
            assert "starts empty" in text and "your real app" in text
            assert "first account" in text and "setting in the compose file" in text
    # Not for reasons that have nothing to do with a login.
    for why in (run.CAPTCHA, run.NO_LOGIN, run.TOO_MANY_REQUESTS, run.ONLY_ERRORS, run.FAILED):
        script, person = run._advice_for(why, has_login=True)
        assert "starts empty" not in script + " ".join(person)


def test_ssh_tunnel_explains_what_to_replace_if_the_address_is_internal(monkeypatch):
    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.2 50000 172.16.0.4 22")
    monkeypatch.setattr(run.getpass, "getuser", lambda: "me")
    person = FakePerson()
    run._show_tunnel(person, 4000)
    assert "ssh -N -L 4000:127.0.0.1:4000 me@172.16.0.4" in person.screen
    assert "If 172.16.0.4 doesn't connect, replace it with the address you use for SSH." in (
        person.screen
    )

    # Without SSH_CONNECTION, stay silent.
    monkeypatch.delenv("SSH_CONNECTION")
    person = FakePerson()
    run._show_tunnel(person, 4000)
    assert person.screen == ""


@pytest.mark.parametrize(
    ("why", "other_port", "login", "want_user", "want_manual", "want_env"),
    [
        ("could not create an account or log in", False, None, True, True, False),
        ("could not create an account or log in", False, ("me", "pw"), False, True, False),
        ("the app did not accept this --user and --password", False, None, False, True, False),
        ("found no login or sign-up page", False, None, False, True, False),
        (
            "found no login page, but a field for a secret or code that we don't have."
            " If its setup needs one, its log may say where it is",
            False,
            None,
            False,
            True,
            False,
        ),
        ("the start page did not open", False, None, False, True, False),
        ("the sign-up page has a captcha", False, None, False, True, False),
        ("the app only answered with errors", False, None, False, True, False),
        ("the app said that there were too many requests", False, None, False, True, False),
        ("the app said that there were too many requests", False, ("me", "pw"), False, True, False),
        # Our own problem, so nothing about a login helps.
        ("the automatic browser failed: 'int' has no 'x'", False, None, False, True, False),
        ("the automatic browser failed: Timeout", False, ("me", "pw"), False, True, False),
        ("the automatic browser stopped.", False, None, False, True, False),
        (
            "the automatic browser stopped, because it took too long",
            False,
            None,
            False,
            True,
            False,
        ),
        # A loose word inside another reason does not trigger a special case.
        ("something else about captcha", False, None, True, True, False),
        ("something else about verify your email", False, None, True, True, False),
        (
            "the app wants to verify your email address, and no email can arrive in the sandbox",
            False,
            None,
            False,
            False,
            True,
        ),
        ("Choose that one with --port 8443", True, None, False, False, False),
    ],
)
def test_non_interactive_login_advice_matches_each_reason(
    monkeypatch, why, other_port, login, want_user, want_manual, want_env
):
    class Browser(contextlib.nullcontext):
        steps = []

        def __init__(self, *args, **values):
            super().__init__(self)

    def use_the_app(self):
        raise run.CannotEnter(why, other_port=other_port)

    monkeypatch.setattr(run, "AutomaticBrowser", Browser)
    monkeypatch.setattr(run.ByBrowser, "use_the_app", use_the_app)
    monkeypatch.setattr(run._Test, "explain_crashes", lambda self: [])
    monkeypatch.setattr(run._Test, "save_help", lambda self, *_: None)
    replayer = run.Replayer("http://127.0.0.1:9", "s3cret", proxy_runs=lambda: True)
    parts = SimpleNamespace(own=None, places={}, container_ports={}, replayer=replayer)
    parts.entry = ("web", 80)
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "a log")
    person = FakePerson(interactive=False)
    test = run._Test(
        person, "0123456789ab", 4000, "canary", Options(login=login), [], [], {}, parts
    )
    with contextlib.ExitStack() as stack, pytest.raises(SandboxError) as error:
        test.get_in(stack)
    message = str(error.value)
    rest = message.removeprefix(f"The automatic browser could not get in: {why}.")
    assert ("--user" in rest) == want_user
    assert ("--manual" in message) == want_manual
    assert ("--env-file" in message) == want_env


@pytest.mark.parametrize(
    ("why", "steps", "want_user", "want_exists"),
    [
        # No sign-up sent, login page exists -> tell how to pass --user, omit "already exists".
        (
            "could not create an account or log in",
            [
                {"tries": "signing up"},
                {"opened": "http://127.0.0.1:4000/signup", "status": 404},
                {"tries": "a well-known login"},
                {"pressed": "Log in", "sent": [["http://127.0.0.1:4000/login", 401]]},
            ],
            True,
            False,
        ),
        # Sign-up WAS sent -> include "If your account already exists".
        (
            "could not create an account or log in",
            [
                {"tries": "signing up"},
                {"pressed": "Sign up", "sent": [["http://127.0.0.1:4000/signup", 200]]},
                {"tries": "a well-known login"},
            ],
            True,
            True,
        ),
        # No login page found -> do NOT suggest --user.
        ("found no login or sign-up page", [{"tries": "signing up"}], False, False),
        # Email verification -> mention --env-file, not --user.
        (
            "the app wants to verify your email address, and no email can arrive in the sandbox",
            [{"tries": "signing up"}, {"pressed": "Sign up", "sent": [["http://x/s", 200]]}],
            False,
            True,
        ),
        # Captcha -> do not suggest --user.
        ("the sign-up page has a captcha", [{"tries": "signing up"}], False, False),
        # Server errors -> do not suggest --user.
        ("the app only answered with errors", [], False, False),
        ("the app said that there were too many requests", [], False, False),
        # Our own problem -> do not suggest --user.
        ("the automatic browser failed: 'int' has no 'x'", [], False, False),
    ],
)
def test_interactive_login_advice_and_existing_account_hint(
    monkeypatch, why, steps, want_user, want_exists
):
    class Browser(contextlib.nullcontext):
        user = "unlatched"
        password = "Unlatched-test-7"

        def __init__(self, *args, **values):
            super().__init__(self)
            self.steps = steps

        def remove(self):
            removed.append(self)

    def use_the_app(self):
        raise run.CannotEnter(why)

    monkeypatch.setattr(run, "AutomaticBrowser", Browser)
    monkeypatch.setattr(run.ByBrowser, "use_the_app", use_the_app)
    monkeypatch.setattr(run, "find_setup_code", lambda run_id: SimpleNamespace(code=""))
    monkeypatch.setattr(run, "ByHand", lambda *args: SimpleNamespace(use_the_app=lambda: None))
    monkeypatch.setattr(run._Test, "explain_crashes", lambda self: [])
    monkeypatch.setattr(run._Test, "save_help", lambda self, *_: None)
    let_in, removed = [], []
    monkeypatch.setattr(sandbox, "let_people_in", lambda *args: let_in.append(args) or True)
    replayer = run.Replayer("http://127.0.0.1:9", "s3cret", proxy_runs=lambda: True)
    parts = SimpleNamespace(
        own=None, places={}, container_ports={}, replayer=replayer, way_out=lambda: None
    )
    parts.entry = ("web", 80)
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "a log")
    person = FakePerson(interactive=True)
    test = run._Test(person, "0123456789ab", 4000, "canary", Options(), [], [], {}, parts)
    with contextlib.ExitStack() as stack:
        test.get_in(stack)
    # Until now only the automatic browser could use the app.
    assert let_in == [("0123456789ab", 4000)]
    assert removed  # one that hangs would still use the app, and we would think it is the user
    assert ("--user" in person.screen) == want_user
    assert ("already exists" in person.screen) == want_exists
    if why == run.VERIFY_EMAIL:
        assert "--env-file" in person.screen
        assert "No email can arrive in your own browser either" in person.screen
        assert "try in your own browser" not in person.screen


def test_the_advice_after_too_many_requests_is_about_that_limit():
    from unlatched import browser

    assert run.TOO_MANY_REQUESTS is browser.TOO_MANY_REQUESTS
    for has_login in (False, True):
        script, person = run._advice_for(run.TOO_MANY_REQUESTS, has_login=has_login)
        for text in (script, " ".join(person)):
            assert "setting for this limit" in text and "for the test" in text
        # A new run starts with an empty app. So waiting only helps for the one that still runs.
        assert "wait" not in script.lower()
        assert "Wait a few minutes" in " ".join(person)

    for other in (run.ONLY_ERRORS, run.NO_START, run.BAD_LOGIN, "could not log in"):
        script, person = run._advice_for(other)
        assert "limit" not in script + " ".join(person)


def test_a_failed_download_says_which_variable_has_no_value(monkeypatch):
    monkeypatch.setattr(sandbox, "has_image", lambda image: False)
    failed = SimpleNamespace(returncode=1, stdout="", stderr="")
    monkeypatch.setattr(sandbox, "_pull", lambda image, say: failed)

    def why(image):
        services = {"web": {"image": image}}
        empty = {"me/app:": ["VERSION"]}
        with pytest.raises(sandbox.SandboxError) as error:
            run._get_ready(FakePerson(), {"services": services}, Options(manual=True), empty)
        return str(error.value)

    text = why("me/app:")
    assert "me/app:" in text and "VERSION has no value" in text and "--env-file" in text
    assert "docker compose build" not in text
    # The version is there, so this one can be an image that the user has to build.
    assert "docker compose build" in why("me/app:1") and "VERSION" not in why("me/app:1")


def test_browser_download_message_says_4_gb(monkeypatch):
    monkeypatch.setattr(sandbox, "has_image", lambda image: False)

    def pull(images, *, tell=None):
        assert tell is not None
        tell("Downloading a...")
        tell(f"Downloading {run.automatic.IMAGE}...")
        tell("Still downloading...")

    monkeypatch.setattr(sandbox, "pull_images", pull)
    monkeypatch.setattr(run.automatic, "download_packages", lambda: None)
    person = FakePerson()
    run._get_ready(person, {"services": {"web": {"image": "a"}}}, Options())
    assert "4 GB" in person.screen
    assert "2.5 GB" not in person.screen
    assert "Downloading a..." in person.screen
    assert "Still downloading..." in person.screen
    # The automatic browser was already announced above, so its digest line is not repeated.
    assert f"Downloading {run.automatic.IMAGE}..." not in person.screen

    # Already downloaded: stay silent.
    monkeypatch.setattr(sandbox, "has_image", lambda image: True)
    monkeypatch.setattr(sandbox, "pull_images", lambda images, **_: None)
    person = FakePerson()
    run._get_ready(person, {"services": {"web": {"image": "a"}}}, Options())
    assert person.screen == ""


def test_wait_until_ready_gets_person_show(docker_calls, monkeypatch):
    seen = []
    monkeypatch.setattr(
        sandbox, "wait_until_ready", lambda *args, tell=None, **_: seen.append(tell)
    )
    person = FakePerson(interactive=False)
    assert run_app(TINY, person) == "report"
    assert seen == [person.show]


def test_wait_for_other_parts_passes_tell(monkeypatch):
    seen = []
    monkeypatch.setattr(
        sandbox, "wait_until_ready", lambda *args, tell=None, **_: seen.append(tell)
    )
    monkeypatch.setattr(sandbox, "secret", lambda run_id: "s3cret")
    monkeypatch.setattr(run, "find_own_address", lambda *args: None)
    project = {
        "services": {
            "web": {"ports": [{"published": "3000", "target": 3000}]},
            "api": {"ports": [{"published": "8000", "target": 8000}]},
        }
    }
    person = FakePerson(interactive=False)
    part = run.Parts("0123456789ab", 4000, project, ("web", 3000), "", tell=person.show)
    part.wait_for({"localhost:8000"})
    assert seen == [person.show]


def test_every_login_advice_reason_matches_browser():
    import ast
    from pathlib import Path

    from unlatched import browser

    assert run.VERIFY_EMAIL is browser.VERIFY_EMAIL
    assert run.CAPTCHA is browser.CAPTCHA
    assert run.ONLY_ERRORS is browser.ONLY_ERRORS
    assert run.EVERY_PAGE_FAILED is browser.EVERY_PAGE_FAILED
    assert run.NOTHING_SENT is browser.NOTHING_SENT

    tree = ast.parse(Path(browser.__file__).read_text(encoding="utf-8"))
    strings = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    for reason in run.LOGIN_ADVICE:
        assert reason in strings, f"Not found in browser.py: {reason!r}"


@pytest.mark.parametrize(
    ("counts", "expected"),
    [
        ({"pages": 1, "made": 1, "uploads": 1}, "opened 1 page, sent 1 form, uploaded 1 file"),
        ({"pages": 0, "made": 2, "uploads": 0}, "opened 0 pages, sent 2 forms, uploaded 0 files"),
        (
            {"pages": 1, "made": 1, "uploads": 0, "dropped_upload": True},
            "opened 1 page, sent 1 form, uploaded 0 files, also sent a file, but the app did not "
            "show if it took it",
        ),
    ],
)
def test_browser_summary_uses_singular_for_one(counts, expected):
    class Browser:
        asked = set()

        def do(self, command, **values):
            if command == "use":
                none = {"failed_uploads": 0, "dropped_upload": False, "pages_left": False}
                return {"ok": True, **none, **counts}
            return {"ok": True}

    person = FakePerson()
    parts = SimpleNamespace(own=None, wait_for=lambda asked: [], find_own=lambda asked: False)
    visitor = run.ByBrowser(person, run.Recording("0123456789ab"), Browser(), parts)
    visitor.get_in = lambda: None
    visitor.use_the_app()
    assert expected.replace(", also", " also") in " ".join(person.screen.split())
    assert visitor.used == expected  # for the saved report
