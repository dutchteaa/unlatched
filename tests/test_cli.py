"""The whole flow, with `httpx` in place of a person, and what happens when it is cut short."""

import json
import os
import re
import signal
import subprocess
import sys
import time
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import TINY, FakePerson, address, docker, docker_objects, eventually
from test_report import FINE, LEAK, report, result
from typer.testing import CliRunner

from unlatched import cli, run, sandbox
from unlatched.automatic import SetupCode
from unlatched.classify import Verdict
from unlatched.cli import app
from unlatched.compare import ReportError
from unlatched.compose import ComposeError
from unlatched.record import RecordingError
from unlatched.report import to_json
from unlatched.run import Options, run_app, tunnel_command

UNLATCHED = [sys.executable, "-m", "unlatched.cli", "--manual"]
MANUAL = Options(manual=True)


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
def test_a_login_from_the_test_values_is_tried(tmp_path, compose_file, monkeypatch):
    # Without this, the app has the account from --env-file, and the browser doesn't use it.
    path = compose_file({"web": {"image": "a", "build": ".", "env_file": ".env", "expose": ["80"]}})
    (tmp_path / ".env").write_text("ADMIN_USER=real\nADMIN_PASSWORD=real")
    (tmp_path / "test.env").write_text("ADMIN_USER=boss\nADMIN_PASSWORD='a$b'")
    monkeypatch.setattr(run, "_get_ready", lambda *args: None)
    for step in ("check_isolation", "start", "wait_until_ready"):
        monkeypatch.setattr(sandbox, step, lambda *args, **_: None)
    monkeypatch.setattr(run.Replayer, "get", lambda *args: None)  # there is no proxy
    monkeypatch.setattr(sandbox, "app_containers", lambda run_id: [("web-1", "web")])
    monkeypatch.setattr(sandbox, "container_log", lambda *args, **_: "Admin password: made-up-1")
    seen = []
    monkeypatch.setattr(
        run, "_Test", lambda *args, **values: seen.extend([args[5], values]) or 1 / 0
    )
    with pytest.raises(ZeroDivisionError):
        run_app(path, FakePerson(), Options(env_file=tmp_path / "test.env"))
    logins, others = seen
    assert logins == [("boss", "a$b"), ("admin", "made-up-1")]
    # The help file may not have the name of an own image, or a value from --env-file.
    assert others["self_built"] == {"web"}
    assert "boss" in others["test_values"]


@pytest.mark.docker
def test_errors_exit_with_2(compose_file):
    # 1 means "found something", so a failure must never use it.
    path = compose_file({"web": {"build": "."}})
    wrong = [
        *([str(path)], ["gone.yml"], ["clean", "not-a-run"], ["--nope"]),
        *([str(path), "--user", "me"], [str(path), "--manual", "--yes"]),
    ]
    for args in wrong:
        assert CliRunner().invoke(app, args).exit_code == 2, args


@pytest.mark.docker
def test_unexpected_errors_and_closed_input_exit_with_2(compose_file, monkeypatch):
    path = compose_file({"web": {"image": "a"}})
    assert CliRunner().invoke(app, [str(path)], input="").exit_code == 2
    monkeypatch.setattr(sandbox, "parse_compose", lambda *a: 1 / 0)
    assert CliRunner().invoke(app, [str(path)]).exit_code == 2


def test_text_from_an_app_can_not_control_the_terminal(capsys):
    cli.Prompts().show("caf\u00e9 \x1b[31mred\x07\x9b\n\tnext")
    assert capsys.readouterr().out == "café [31mred\n\tnext\n"


def test_no_prompt_or_error_can_control_the_terminal(monkeypatch, tmp_path):
    # Settings and messages come from the compose file, and the user has to decide with these.
    bad, shown = "\x1b]0;TITLE\x07\x1b[2J\x9b", []

    def prompt(text, default=None, **options):
        shown.append(f"{text}{default}")
        return default if default is not None else ""

    monkeypatch.setattr(cli.typer, "prompt", prompt)
    monkeypatch.setattr(cli.typer, "confirm", lambda text: shown.append(text))
    prompts = cli.Prompts()
    # Pressing Enter still gives the real value, also if we can't show all of it.
    assert prompts.ask(f"Use{bad}", f"value{bad}") == f"value{bad}"
    prompts.confirm(f"Sure{bad}?")
    prompts.wait(f"Enter{bad}")
    assert len(shown) == 3
    assert all(text.isprintable() for text in shown)

    errors = [ComposeError, sandbox.SandboxError, ReportError, RecordingError, RuntimeError]
    for error in errors:

        def fails(*args, error=error):
            raise error(f"wrong{bad}")

        monkeypatch.setattr(cli, "run_app", fails)
        result = CliRunner().invoke(app, ["a.yml", "--yes"])
        assert result.exit_code == 2
        assert "wrong" in result.output
        assert not set(result.output) & set(bad[:1] + "\x07\x9b")

    def full(*args):
        raise OSError(28, f"No space{bad}")

    monkeypatch.setattr(cli, "run_app", lambda *args: SimpleNamespace(found=True))
    monkeypatch.setattr(cli, "save_report", full)
    result = CliRunner().invoke(app, ["a.yml", "--yes", "--output", str(tmp_path)])
    assert "No space" in result.output
    assert "\x1b" not in result.output


def test_an_error_without_a_text_is_explained(monkeypatch, tmp_path):
    def swapped(*args):
        raise OSError(None, None)

    monkeypatch.setattr(cli, "run_app", lambda *args: SimpleNamespace(found=True))
    monkeypatch.setattr(cli, "save_report", swapped)
    result = CliRunner().invoke(app, ["a.yml", "--yes", "--output", str(tmp_path)])
    assert "None" not in result.output
    assert "folder changed" in result.output
    assert result.exit_code == 1


TALKS = """
from unlatched import cli
def run_app(*args):
    for _ in range(50):
        cli.typer.echo("x" * 10000)
cli.run_app = run_app
cli.app(["a.yml", "--yes"])
"""


@pytest.mark.parametrize("closed", [["stdout"], ["stdout", "stderr"]])
def test_output_that_nobody_reads_is_a_failure(closed):
    # As with `| head`, or when the terminal closes. A 1 would mean that something was found.
    pipe = subprocess.PIPE
    with subprocess.Popen([sys.executable, "-c", TALKS], stdout=pipe, stderr=pipe) as process:
        for name in closed:
            getattr(process, name).close()
        assert process.wait(30) == 2
        if "stderr" not in closed:
            assert b"Traceback" not in process.stderr.read()


def test_a_report_that_can_not_be_saved_does_not_hide_the_result(monkeypatch, tmp_path):
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(cli, "run_app", lambda *args: SimpleNamespace(found=True))
    result = CliRunner().invoke(app, ["a.yml", "--yes", "--output", str(tmp_path / "file")])
    assert "Could not save the report" in result.output
    assert result.exit_code == 1


def test_a_wrong_report_to_compare_with_stops_before_anything_starts(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "run_app", lambda *args: pytest.fail("the app was started"))
    for name in ("gone.json", "docker-compose.yml"):
        (tmp_path / "docker-compose.yml").write_text("services: {}")
        result = CliRunner().invoke(app, ["a.yml", "--yes", "--compare", str(tmp_path / name)])
        assert result.exit_code == 2
        assert name in result.output


def test_the_old_report_is_read_before_the_new_one_replaces_it(monkeypatch, tmp_path):
    # Both have the same name, unless the user chooses another folder.
    old = tmp_path / "unlatched-report.json"
    old.write_text(to_json(report([LEAK])))
    seen = []

    def run(file, person, options):
        seen.append(options.compare)
        return report([FINE])

    monkeypatch.setattr(cli, "run_app", run)
    result = CliRunner().invoke(
        app, ["a.yml", "--yes", "--compare", str(old), "--output", str(tmp_path)]
    )
    assert result.exit_code == 0
    assert [f.paths for f in seen[0].findings] == [[LEAK.path]]
    assert json.loads(old.read_text())["findings"] == []


def test_seeing_only_the_start_page_is_a_failure(monkeypatch, tmp_path):
    # Without this, a script would take it for a clean result.
    start = result("/", Verdict.PROTECTED)
    for results, code in (([start], 2), ([], 2), ([start, FINE], 0), ([start, LEAK], 1)):
        monkeypatch.setattr(cli, "run_app", lambda *args, r=results: report(r))
        args = ["a.yml", "--yes", "--output", str(tmp_path)]
        assert CliRunner().invoke(app, args).exit_code == code
        assert (tmp_path / "unlatched-report.json").exists()


def test_a_part_that_stopped_is_a_failure(monkeypatch, tmp_path):
    for results, code in (([FINE], 2), ([LEAK], 1)):
        monkeypatch.setattr(cli, "run_app", lambda *args, r=results: report(r, crashed=["db"]))
        args = ["a.yml", "--yes", "--output", str(tmp_path)]
        assert CliRunner().invoke(app, args).exit_code == code


def test_pages_that_did_not_load_completely_are_a_failure(monkeypatch, tmp_path):
    missed = ["https://127.0.0.1:4000/app.js"]
    for results, code in (([FINE], 2), ([LEAK], 1)):
        monkeypatch.setattr(cli, "run_app", lambda *args, r=results: report(r, not_loaded=missed))
        args = ["a.yml", "--yes", "--output", str(tmp_path)]
        assert CliRunner().invoke(app, args).exit_code == code


def test_a_run_that_was_cut_short_is_a_failure(monkeypatch, tmp_path):
    for results, code in (([FINE], 2), ([LEAK], 1)):
        monkeypatch.setattr(
            cli, "run_app", lambda *args, r=results: report(r, not_complete=["the time was up"])
        )
        args = ["a.yml", "--yes", "--output", str(tmp_path)]
        assert CliRunner().invoke(app, args).exit_code == code


def test_people_can_see_their_version():
    # Bug reports ask for it. This must not be taken for the name of a compose file.
    result = CliRunner().invoke(app, ["--version"])
    assert result.exit_code == 0
    assert result.output == f"unlatched {version('unlatched')}\n"


@pytest.mark.parametrize("args", [[], ["--help"]])
def test_help_gives_an_example_and_points_to_all_options(args):
    result = CliRunner().invoke(app, args)
    # On GitHub Actions, Rich colours the option inside `unlatched run --help`.
    output = re.sub(r"\x1b\[[;?0-9]*[a-zA-Z]", "", result.output)
    assert "unlatched docker-compose.yml" in output
    assert "unlatched run --help" in output


def test_clean_says_what_it_does_not_remove(monkeypatch, state_dir):
    removed = []
    monkeypatch.setattr(sandbox, "leftover_runs", lambda: ["0123456789ab"])
    monkeypatch.setattr(sandbox, "not_ours", lambda: ["live", "live-data"])
    monkeypatch.setattr(cli, "clean_up", removed.append)
    result = CliRunner().invoke(app, ["clean"], input="y\n")
    assert result.exit_code == 0
    assert removed == ["0123456789ab"]
    assert "live, live-data" in result.output
    assert "not removed" in result.output
    assert "another user" in result.output
    # Not if you ask for one run.
    result = CliRunner().invoke(app, ["clean", "0123456789ab"], input="n\n")
    assert "live" not in result.output


def test_clean_goes_on_after_a_run_that_can_not_be_removed(monkeypatch, state_dir):
    removed = []

    def clean_up(run_id):
        if run_id.startswith("0"):
            raise sandbox.SandboxError("it is in another Docker")
        removed.append(run_id)

    monkeypatch.setattr(sandbox, "leftover_runs", lambda: ["0123456789ab", "a123456789ab"])
    monkeypatch.setattr(sandbox, "not_ours", lambda: ["live"])
    monkeypatch.setattr(cli, "clean_up", clean_up)
    result = CliRunner().invoke(app, ["clean"], input="y\ny\n")
    assert result.exit_code == 2
    assert removed == ["a123456789ab"]
    assert "it is in another Docker" in result.output
    assert "Removed 0123456789ab" not in result.output
    assert "Removed a123456789ab" in result.output
    assert "live" in result.output


def test_options_work_before_the_file_name():
    result = CliRunner().invoke(app, ["--keep", "gone.yml"])
    assert "gone.yml" in result.output


def test_missing_docker_gives_one_clear_message_for_run_and_clean(
    compose_file, monkeypatch, state_dir, tmp_path
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))

    def missing(*args, **options):
        raise FileNotFoundError(2, "No such file or directory", args[0][0])

    monkeypatch.setattr(sandbox.subprocess, "Popen", missing)
    path = compose_file({"web": {"image": "a"}})
    for args in ([str(path), "--yes"], ["clean"]):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 2
        assert "Docker is not installed" in result.output
        assert "Traceback" not in result.output
        assert "FileNotFoundError" not in result.output
        assert "Nothing to remove" not in result.output
    assert not state_dir.exists() or not list(state_dir.iterdir())


@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (
            "permission denied while trying to connect to the docker API at "
            "unix:///var/run/docker.sock",
            "docker",
        ),
        (
            "Cannot connect to the Docker daemon at unix:///nowhere.sock. "
            "Is the docker daemon running?",
            "Is Docker running?",
        ),
        (
            "failed to connect to the docker API at unix:///nowhere.sock; "
            "check if the path is correct and if the daemon is running: "
            "dial unix /nowhere.sock: connect: no such file or directory",
            "Is Docker running?",
        ),
    ],
)
def test_unreachable_or_denied_docker_says_it_once_and_leaves_no_folder(
    compose_file, monkeypatch, state_dir, tmp_path, stderr, expected
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    path = compose_file({"web": {"image": "a"}})
    project = {"services": {"web": {"image": "a", "expose": ["80"]}}}

    def fake_run(args, *, env=None, show=False, timeout=None):
        if args[:2] == ["docker", "compose"] and "config" in args:
            return SimpleNamespace(
                returncode=0,
                stdout="{}" if "--variables" in args else json.dumps(project),
                stderr="",
            )
        return SimpleNamespace(returncode=1, stdout="", stderr=stderr)

    monkeypatch.setattr(sandbox, "_run", fake_run)
    result = CliRunner().invoke(app, [str(path), "--yes"])
    assert result.exit_code == 2
    assert expected in result.output
    assert "docker` group" in result.output
    assert result.output.count("docker` group") == 1
    assert "Downloading the automatic browser" not in result.output
    assert not state_dir.exists() or not list(state_dir.iterdir())


@pytest.mark.parametrize(
    ("info", "address", "expected"),
    [
        ({"SecurityOptions": ["name=seccomp,profile=builtin", "name=rootless"]}, "", "rootless"),
        ({"OperatingSystem": "Docker Desktop"}, "", "Docker Desktop"),
        ({"Name": "another-box"}, "tcp://192.0.2.1:2375", "another computer"),
        ({"Name": "another-box"}, "ssh://me@another-box", "another computer"),
    ],
)
def test_a_docker_that_can_not_work_stops_before_anything_is_downloaded(
    compose_file, monkeypatch, state_dir, tmp_path, info, address, expected
):
    path = compose_file({"web": {"image": "a"}})
    project = {"services": {"web": {"image": "a", "expose": ["80"]}}}
    asked = []

    def fake_run(args, **_):
        asked.append(args[1])
        texts = {
            "compose": "{}" if "--variables" in args else json.dumps(project),
            "info": json.dumps(info),
            "context": address or "unix:///var/run/docker.sock",
        }
        return SimpleNamespace(returncode=0, stdout=texts[args[1]], stderr="")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr(sandbox, "_run", fake_run)
    result = CliRunner().invoke(app, [str(path), "--yes"])
    assert result.exit_code == 2
    assert expected in result.output
    assert "needs the normal Docker Engine" in result.output
    assert set(asked) <= {"info", "context"}  # so no pull, network or container
    assert not state_dir.exists() or not list(state_dir.iterdir())


# The other modules are loaded first, because they also look at the name of the system.
ON_ANOTHER_SYSTEM = """
import sys, httpx, typer, yaml
sys.platform = sys.argv.pop(1)
try:
    from unlatched.cli import app
finally:
    print("loaded the rest:", "unlatched.run" in sys.modules)
app()
"""


def on_another_system(name, *args):
    command = [sys.executable, "-c", ON_ANOTHER_SYSTEM, name, *args]
    return subprocess.run(command, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("args", [["--version"], ["--help"], ["docker-compose.yml", "--yes"]])
def test_windows_gets_one_clear_sentence(args):
    result = on_another_system("win32", *args)
    assert result.returncode == 2  # 1 means that something was found
    assert result.stderr.strip() == (
        "unlatched only works on Linux, with the normal Docker Engine. "
        "A virtual machine with Linux works too."
    )
    # Some modules need Linux, so they can't be loaded before this.
    assert result.stdout.strip() == "loaded the rest: False"


@pytest.mark.skipif(sys.platform == "win32", reason="Windows does not have the signals")
@pytest.mark.parametrize("name", ["linux", "darwin"])
def test_other_systems_are_not_stopped_by_the_sentence_for_windows(name):
    result = on_another_system(name, "--version")
    assert result.returncode == 0, result.stderr
    assert version("unlatched") in result.stdout


def test_overwriting_an_earlier_report_is_mentioned(monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "run_app", lambda *args: report([FINE]))
    args = ["a.yml", "--yes", "--output", str(tmp_path)]
    first = CliRunner().invoke(app, args)
    assert first.exit_code == 0
    assert "Saved as" in first.output
    assert "replaced" not in first.output
    second = CliRunner().invoke(app, args)
    assert second.exit_code == 0
    assert "replaced the earlier report" in second.output
    assert "--output" in second.output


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
        report = run_app(TINY, person, MANUAL)

    assert person.steps == []
    assert "https://tiny.example.com" in person.screen
    assert "server.py" in person.screen
    # The address is on the screen before it works, and on SSH it is not the browser's machine.
    before, ready = person.screen.split("The app is ready")
    assert "does not work yet" in before
    assert "ssh -N -L " in ready
    assert "private window" in ready
    assert "anyway?" not in ready
    assert "3 can change something" in ready
    # This app uses the same session for everyone, so logging out can't end it.
    [finding] = report.findings
    assert finding.title == "You stay logged in after logging out"
    assert report.untested_ports == ["web on port 5353/udp"]
    assert report.sign_up.startswith("not tested")
    # In someone's own browser, we can't see what the pages contact.
    assert report.contacted.services == {"web": ["updates.example.com"]}
    assert report.contacted.pages is None
    assert "web: updates.example.com" in ready
    assert "/notes" in finding.paths
    assert docker_objects(seen["run"]) == []
    assert list(state_dir.iterdir()) == []


def test_people_are_warned_if_the_app_can_send_them_to_their_real_one():
    # Before the first step, because opening the app is already enough.
    person = FakePerson(agree=False, steps=["not reached"])
    visitor = run.ByHand(person, None, 4000, "unlatched-0a1b2c3d", way_out="http://localhost:3000")
    with pytest.raises(KeyboardInterrupt):
        visitor.use_the_app()
    assert "http://localhost:3000" in person.screen
    assert "your real app" in person.screen
    assert person.steps == ["not reached"]


def test_people_see_where_the_code_for_the_setup_is_but_not_the_code():
    person = FakePerson()
    code = SetupCode("c0de-1234", "unlatched-r-web-1", "/data/code")
    visitor = run.ByHand(person, run.Recording(sandbox.new_run_id()), 4000, "c", setup_code=code)
    visitor.use_the_app()
    assert "docker exec unlatched-r-web-1 cat /data/code" in person.screen
    assert "c0de-1234" not in person.screen


def test_only_an_app_that_started_with_a_setup_needs_another_browser():
    for answers, wanted in (([], False), (["no"], False), (["Yes"], True)):
        person = FakePerson(answers=answers)
        visitor = run.ByHand(person, run.Recording(sandbox.new_run_id()), 4000, "c")
        visitor.use_the_app()
        [(question, default)] = person.questions
        assert "start with a setup" in question and default == "no"
        assert ("in a private window of another browser" in person.screen) == wanted
        assert "a new app can start with a setup" in " ".join(person.screen.split())


# Before its setup, it has no login page. That page asks for `/methods`, which is open on purpose.
# With only text on its first page, we would first wait to see if the app is still starting.
SETUP = """
import http.server, os
START = "make a password <a href='/'>here</a>"
class App(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        ready = os.path.exists("/tmp/ready")
        mine = "session=letmein" in self.headers.get("Cookie", "")
        pages = {"/": "your notes" if mine else "log in" if ready else START}
        pages |= {"/methods": '["password"]'} if ready else {}
        pages |= {"/me": "me"} if mine else {}
        self.answer(200 if self.path in pages else 401, pages.get(self.path, "log in first"))
    def do_POST(self):
        self.rfile.read(int(self.headers.get("Content-Length", 0)))
        open("/tmp/ready", "w").close()
        self.answer(200, "welcome")
    def answer(self, status, text):
        self.send_response(status)
        self.send_header("Content-Type", "text/html")
        if text == "welcome":
            self.send_header("Set-Cookie", "session=letmein; Path=/")
        self.end_headers()
        self.wfile.write(text.encode())
http.server.ThreadingHTTPServer(("", 80), App).serve_forever()
"""


@pytest.mark.docker
@pytest.mark.parametrize("other", ["other-browser", "same-browser", "with-session"])
def test_the_login_page_after_a_setup_is_seen_by_a_visitor(compose_file, other):
    headers = {} if other == "same-browser" else {"User-Agent": "Another/1.0"}
    if other == "with-session":
        headers["Cookie"] = "session=letmein"

    def set_up(url):
        canary = re.search(r"unlatched-[0-9a-f]{8}", person.screen)[0]
        browser.post(f"{url}/", content=canary)
        for path in ("/", "/me", "/methods"):
            assert browser.get(url + path).status_code == 200

    def visit(url):
        for path in ("/", "/methods", "/me"):
            httpx.get(url + path, headers=headers)

    steps = [lambda url: httpx.get(url), set_up, visit, lambda url: None]
    person = FakePerson(steps=steps, answers=["yes"])
    with httpx.Client() as browser:
        report = run_app(compose_file({"web": {**python(SETUP), "expose": ["80"]}}), person, MANUAL)
    assert person.steps == []
    results = {(p.path, Verdict(p.result)) for p in report.pages if p.check == "without a login"}
    assert ("/me", Verdict.PROTECTED) in results
    if other == "other-browser":
        assert ("/methods", Verdict.PUBLIC) in results
        assert "don't use this step" not in person.screen
    else:
        # Then we can't tell, and it stays what it was without this step.
        assert ("/methods", Verdict.REVIEW) in results
        assert "don't use this step" in person.screen


@pytest.mark.docker
def test_in_your_own_browser_the_app_gets_the_address_of_the_sandbox(compose_file):
    # With its own one, it would send your browser to port 3000, where the real app can be.
    server = (TINY.parent / "server.py").read_text()
    web = {
        "image": "python:3-alpine",
        "command": ["python3", "-u", "-c", server.replace("$", "$$")],
        "environment": {"APP_URL": "http://localhost:3000"},
        "ports": ["3000:8000"],
    }

    def look(url):
        assert httpx.get(f"{url}/away").headers["location"] == f"{url}/login"
        visits.append(url)

    visits = []
    person = FakePerson(steps=[look])
    run_app(compose_file({"web": web}), person, MANUAL)
    assert visits
    assert "APP_URL = http://localhost:3000" in person.screen
    assert "can be your real app" not in person.screen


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
    run_app(TINY, person, MANUAL)
    assert visits == ["forgot", "visited", "visited", "forgot"]
    assert person.agree == []
    assert "did not see unlatched-" in person.screen
    assert "already sent cookies" in person.screen


@pytest.mark.docker
def test_keep_leaves_the_app_running_until_clean(state_dir):
    person = FakePerson()
    run_app(TINY, person, Options(manual=True, keep=True))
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
        run_app(path, person, Options(manual=True, keep=True))
    assert "mount: Operation not permitted" in person.screen
    assert "cap_add" in person.screen.split("Likely cause")[1]
    assert list(state_dir.iterdir()) == []


@pytest.mark.docker
@pytest.mark.parametrize("code", [0, 1])
def test_a_failed_start_does_not_blame_the_log_of_a_part_that_works(compose_file, code):
    # Without the main part there is no app, also if it stopped without an error.
    path = compose_file(
        {
            "web": {
                "image": "python:3-alpine",
                "command": ["sh", "-c", f"sleep 2; echo no database yet; exit {code}"],
                "volumes": ["./data:/data"],
                "expose": ["80"],
            },
            "db": {
                "image": "python:3-alpine",
                "command": ["sh", "-c", "echo locale: not found; sleep 600"],
            },
        }
    )
    person = FakePerson()
    with pytest.raises(sandbox.SandboxError, match="`web` stopped"):
        run_app(path, person, Options(manual=True, service="web"))
    said = person.screen.partition("The last messages from the app:")[2]
    assert "no database yet" in said and "locale: not found" in said
    assert "Likely cause" not in said


@pytest.mark.docker
def test_a_part_that_stops_is_in_the_report_with_its_logs(compose_file):
    path = compose_file(
        {
            "web": {
                "image": "python:3-alpine",
                "command": ["python3", "-m", "http.server", "80"],
                "expose": ["80"],
                "cap_add": ["SYS_ADMIN"],
            },
            "db": {
                "image": "python:3-alpine",
                "command": ["sh", "-c", "echo no password was given; exit 1"],
            },
            # Many apps have a part that only prepares something, and then stops.
            "prepare": {"image": "python:3-alpine", "command": ["true"]},
        }
    )
    person = FakePerson()
    report = run_app(path, person, Options(manual=True))
    assert report.crashed == ["db"]
    explained = person.screen.partition("The last messages from the app:")[2]
    assert "no password was given" in explained
    assert "--- web ---" not in explained
    # A removed setting of another part didn't cause this.
    assert "Likely cause" not in explained


def python(code):
    return {"image": "python:3-alpine", "command": ["python3", "-u", "-c", code]}


SERVE = "import http.server as h; h.test(h.SimpleHTTPRequestHandler, port=80)"
NEEDS_DB = """
import contextlib, socket
database = None
while not database:  # only stop for an answer, so the database can count how often that was
    with contextlib.suppress(OSError):
        database = socket.create_connection(("db", 80), 2)
database.send(b"NAME")
assert database.recv(9)
"""
# It is ready after `web` stopped 6 times. After a fixed time, it could be ready before `web` even
# started, on a busy computer. Docker waits longer after every stop, 3 seconds after the last one.
# After only one stop, it is back before we look.
DATABASE = """
import socket
server, visits = socket.create_server(("", 80)), 0
while True:
    visitor, _ = server.accept()
    visits += visitor.recv(9) == b"web"
    visitor.sendall(b"ready" if visits > 6 else b"")
    visitor.close()
"""


@pytest.mark.docker
def test_an_app_that_stops_until_its_database_is_ready_is_tested(compose_file):
    web = NEEDS_DB.replace("NAME", "web") + SERVE
    web = {**python(web), "restart": "always", "expose": ["80"]}
    # This part takes longer than the one that we open, and it is fine too.
    worker = python("import time; time.sleep(2)" + NEEDS_DB + "time.sleep(600)")
    services = {
        "web": web,
        "worker": {**worker, "restart": "unless-stopped"},
        "db": python(DATABASE),
    }
    person = FakePerson()
    report = run_app(compose_file(services), person, Options(manual=True, service="web"))
    assert "Service `web` stopped, and Docker starts it again." in person.screen
    assert report.crashed == []


@pytest.mark.docker
def test_an_app_that_keeps_stopping_is_broken(compose_file, state_dir):
    web = {**python("raise SystemExit('/data/a: not found')"), "restart": "on-failure:2"}
    web |= {"volumes": ["./data:/data"], "expose": ["80"]}
    person = FakePerson()
    with pytest.raises(sandbox.SandboxError, match="`web` stopped 3 times"):
        run_app(compose_file({"web": web}), person, MANUAL)
    assert "Likely cause: web  volumes" in person.screen
    assert list(state_dir.iterdir()) == []


@pytest.mark.docker
def test_a_part_that_stops_during_the_test_does_not_start_again(compose_file, state_dir):
    # It would run again, and then nobody knows that the pages missed it for a moment.
    stops = "import os, time\nwhile not os.path.exists('/stop'): time.sleep(0.1)\n"
    worker = python(stops + "os.remove('/stop'); raise SystemExit('the disk is full')")
    services = {
        "web": {**python(SERVE), "restart": "always", "expose": ["80"]},
        "worker": {**worker, "restart": "always"},
    }

    def stop_the_worker(url):
        [run_id] = [p.name for p in state_dir.iterdir()]
        name = f"unlatched-{run_id}-worker-1"
        states.append(docker("inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", name))
        docker("exec", name, "touch", "/stop")
        time.sleep(2)

    states = []
    person = FakePerson(steps=[stop_the_worker])
    report = run_app(compose_file(services), person, Options(manual=True, service="web"))
    assert states == ["no"]
    assert report.crashed == ["worker"]
    assert "the disk is full" in person.screen


@pytest.mark.docker
def test_a_database_that_stops_and_that_others_wait_for_is_named(compose_file):
    # Compose doesn't wait for the next try then, so we can only say what happened.
    services = {
        "web": {
            **python(SERVE),
            "restart": "always",
            "expose": ["80"],
            "depends_on": {"db": {"condition": "service_healthy"}},
        },
        "db": {
            **python("raise SystemExit('no password')"),
            "restart": "always",
            "healthcheck": {"test": ["CMD", "true"], "interval": "1s"},
        },
    }
    person = FakePerson()
    with pytest.raises(sandbox.SandboxError, match="did not start"):
        run_app(compose_file(services), person, Options(manual=True, service="web"))
    said = " ".join(person.screen.split())
    assert "Service `db` stopped. Another part only starts if that one is healthy" in said


@pytest.mark.docker
def test_the_part_that_docker_refused_is_named(compose_file):
    # Both have a mount in the place of a file, but Docker never came to the first one.
    services = {
        "api": {**python(SERVE), "volumes": ["/srv/a:/etc/passwd"], "depends_on": ["web"]},
        "web": {**python(SERVE), "volumes": ["/srv/b:/etc/passwd"], "expose": ["80"]},
    }
    person = FakePerson()
    with pytest.raises(sandbox.SandboxError, match="did not start"):
        run_app(compose_file(services), person, Options(manual=True, service="web"))
    assert "Likely cause: web  volumes: /srv/b is not mounted" in person.screen


@pytest.mark.docker
def test_the_log_of_an_app_that_refuses_our_address_is_only_on_the_screen(tmp_path):
    app = Path(__file__).parent / "apps" / "lobby" / "other-name.yml"
    person = FakePerson(interactive=False)
    with pytest.raises(sandbox.SandboxError, match="every page that we opened gave an error: 400"):
        run_app(app, person, Options(output=tmp_path))
    said = "only rooms.example is allowed"
    assert said in person.screen
    # People share this file, and a log can have anything in it.
    shared = (tmp_path / "unlatched-help.md").read_text()
    assert "every page that we opened gave an error: 400" in shared
    assert said not in shared and "rooms.example" not in shared


@pytest.mark.docker
def test_the_user_chooses_when_the_entry_is_unclear(compose_file):
    path = compose_file({"a": {"image": "x", "ports": ["1:80", "2:81"]}, "b": {"image": "y"}})
    person = FakePerson(answers=["nonsense", "9"])
    with pytest.raises(ComposeError, match="--service and --port"):
        run_app(path, person)
    assert "a, port 80" in person.screen
    assert "a, port 81" in person.screen


# --- Cut short --------------------------------------------------------------


@pytest.mark.docker
def test_a_user_that_does_not_exist_is_the_only_cause(compose_file):
    web = {**python(SERVE), "user": "nobody-here", "volumes": ["./data:/data"], "expose": ["80"]}
    person = FakePerson()
    with pytest.raises(sandbox.SandboxError, match="did not start"):
        run_app(compose_file({"web": web}), person, MANUAL)
    assert "Docker refused to start it: unable to find user nobody-here" in person.screen
    assert "Likely cause" not in person.screen


@pytest.mark.docker
def test_a_folder_in_the_home_folder_is_shown_as_the_user_wrote_it(compose_file):
    # Compose gets a home folder of ours, and nobody knows that one.
    volumes = ["~/.app:/data", "${HOME}/other:/other", "/srv/app:/srv"]
    path = compose_file({"web": {"image": "a", "volumes": volumes}})
    person = FakePerson(agree=False)
    with pytest.raises(KeyboardInterrupt):
        run_app(path, person)
    assert "volumes: ~/.app is not mounted (it is outside the compose folder)" in person.screen
    assert "volumes: ~/other is not mounted" in person.screen
    assert "volumes: /srv/app is not mounted" in person.screen
    assert "/unlatched-" not in person.screen


def launch(state_dir, path=TINY):
    """Start the real command, with answers for its questions, and wait for the run folder."""
    process = subprocess.Popen(
        [*UNLATCHED, str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )
    process.stdin.write("y\n\n")  # continue, and accept the suggested address
    process.stdin.flush()
    return process, eventually(lambda: [p.name for p in state_dir.glob("*")])[0]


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
def test_ctrl_c_while_the_app_starts_again_cleans_up(state_dir, compose_file):
    web = {**python("raise SystemExit('no database')"), "restart": "always", "expose": ["80"]}
    process, run = launch(state_dir, compose_file({"web": web}))
    try:
        read_until(process, "starts it again")
        process.send_signal(signal.SIGINT)
        assert process.wait(30) == 2
        time.sleep(2)  # longer than Docker waits before the next try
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
