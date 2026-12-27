"""An app can try to keep a run busy forever, on purpose or not."""

import contextlib
import gzip
import ipaddress
import json
import resource
import sys
import time
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from types import SimpleNamespace

import pytest
from conftest import FakePerson
from test_replay import ALICE, BEFORE, CANARY, COOKIE, SECRET, get, web  # noqa: F401

from unlatched import automatic, run, sandbox
from unlatched.automatic import (
    COMMON_LOGINS,
    AutomaticBrowser,
    StrangerCheck,
    code_files_from_logs,
    logins_from_logs,
)
from unlatched.browser import Visitor
from unlatched.classify import Answer, is_listing, same_page
from unlatched.compare import Check
from unlatched.compose import local_address
from unlatched.record import LOGGED_IN, MORE_NAMES, Phase, RecordingError
from unlatched.replay import (
    PROXY_STOPPED,
    TIME_IS_UP,
    LoggedOutCheck,
    LoginHeaderCheck,
    LogoutCheck,
    OtherAccountCheck,
    Replayer,
    TimeLimit,
    _removes_cookie,
    check_after_logout,
    check_listings,
    check_logged_out,
    check_login_headers,
    check_other_account,
    check_well_known,
    look_again,
    without_credentials,
)
from unlatched.report import _closed, to_json, to_text
from unlatched.run import ByHand, Options, Recording
from unlatched.sandbox import SandboxError
from unlatched.well_known import ADDRESSES, what_it_shows

# Each of these made at least one pattern slow, or could do so.
PIECES = ["<a href=", "<a ", "<h1> ", '"', '"openapi" ', '"swagger":', "password ", "password:"]
PIECES += ["user ", "expires=", "/a", "&abc=d", "a", "A1", " ", "\n", "=", "ref: "]


def page(text, path="/x"):
    return Answer(path, 200, [], text.encode())


READERS = {
    "is_listing": lambda text: is_listing(page(text)),
    "logins_from_logs": logins_from_logs,
    "code_files_from_logs": code_files_from_logs,
    "same_page": lambda text: same_page(page(text), [page(text)] * 2),
    "removes_cookie": _removes_cookie,
    "without_credentials": lambda text: without_credentials(f"/x?{text}", secrets={"s3cret"}),
    "local_address": lambda text: local_address(text, [3000], True),
    **{a.path: lambda text, a=a: what_it_shows(a, page(text)) for a in ADDRESSES},
}


@pytest.mark.parametrize("name", READERS)
def test_text_that_is_made_to_be_slow_is_not_slow(name):
    # Twice the text may take twice as long, but not four times. Then 5 MB would take hours.
    for piece in PIECES:
        started = time.perf_counter()
        READERS[name]((piece * 100_000)[:100_000])
        assert time.perf_counter() - started < 2, piece


@pytest.mark.parametrize("value", ["0" + " " * 60_000 + "x", "0;" + " " * 60_000 + "x"])
def test_a_long_refresh_header_is_not_slow(value):
    started = time.process_time()
    assert not sandbox._is_reloading_page("", value)
    assert not sandbox._is_reloading_page(f'<meta http-equiv=refresh content="{value}">')
    assert time.process_time() - started < 1
    assert sandbox._is_reloading_page("", "5" + " " * 100 + "; url=/")


@pytest.mark.parametrize("piece", ["<", "<!--", "< on", "<x on" + "a" * 50, "<meta ", " on ="])
def test_a_start_page_that_is_made_to_be_slow_is_not_slow(piece):
    size = sandbox.START_PAGE_LIMIT
    started = time.process_time()
    sandbox._has_something_to_do((piece * size)[:size])
    sandbox._has_something_to_do("<x" + (piece.strip("<") * size)[:size])
    assert time.process_time() - started < 1


def test_an_address_with_thousands_of_values_is_not_slow():
    path = "/x?" + "&".join(f"a=value{number}" for number in range(20_000))
    text = "<p>hello</p>" * 10_000
    started = time.perf_counter()
    assert same_page(page(text, path), [page(text, path)] * 2)
    assert time.perf_counter() - started < 5


# --- One limit for the whole run --------------------------------------------


def run_all_checks(web, limit):  # noqa: F811
    web.pages["/files/"] = "<title>Index of /</title>"
    web.pages["/me"] = lambda request: "me" if "Cookie" in request.headers else (401, {}, "")
    opened = [get(path, COOKIE) for path in ("/me", "/files/a.txt")]
    recorded = {BEFORE: [get("/")], ALICE: opened, Phase(LOGGED_IN, "account 2", 20.0): opened}
    replayer = Replayer(web.url, SECRET, pause=0, limit=limit)
    first = check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
    return first, replayer, [
        check_listings(replayer, recorded, canary=CANARY).closed,
        check_well_known(replayer, recorded, {}).asked,
    ]  # fmt: skip


def test_nothing_more_is_tested_when_the_time_is_up(web):  # noqa: F811
    limit = TimeLimit(0)
    first, replayer, others = run_all_checks(web, limit)
    assert first.results == []
    assert others == [[], 0]
    assert limit.not_complete == [TIME_IS_UP]
    # We never looked for private pages, so we can't say that there are none.
    assert check_after_logout(replayer, first, [get("/logout")]).not_tested == TIME_IS_UP
    assert check_login_headers(replayer, first, ["bob"], canary=CANARY).not_tested == TIME_IS_UP


def test_what_was_not_reached_is_not_called_closed(web):  # noqa: F811
    limit = TimeLimit()
    first, replayer, others = run_all_checks(web, limit)
    assert first.private and first.protected and all(others[1:])
    assert not limit.not_complete
    limit.end = 0
    look_again(replayer, first)
    assert not first.session_ended
    first.protected[0] = replace(first.protected[0], has_canary=True)
    for check in (
        check_after_logout(replayer, first, [get("/logout")]),
        check_other_account(replayer, first, [get("/me", COOKIE)], canary=CANARY),
        check_login_headers(replayer, first, ["bob"], canary=CANARY),
    ):
        assert check.not_tested == TIME_IS_UP
    assert limit.not_complete == [TIME_IS_UP]


def test_time_for_the_user_does_not_count():
    limit = TimeLimit(0.2)
    with limit.paused():
        time.sleep(0.4)
    assert limit.left > 0.1


def test_the_user_can_take_as_long_as_they_want(state_dir, monkeypatch):
    limit = TimeLimit(0.2)
    person = FakePerson()
    person.wait = lambda text: time.sleep(0.15)
    visitor = ByHand(person, Recording("0123456789ab"), 4000, CANARY, limit=limit)
    visitor.use_the_app()
    visitor.log_out()
    assert limit.left > 0.05


def test_time_for_a_question_before_the_first_step_does_not_count(state_dir):
    limit = TimeLimit(0.2)
    person = FakePerson()
    person.confirm = lambda question: time.sleep(0.4) or True
    way_out = "http://localhost:3000"
    ByHand(person, Recording("0123456789ab"), 4000, CANARY, way_out, limit=limit).use_the_app()
    assert limit.left > 0.05


@pytest.mark.parametrize("answers", ["nothing", "too many"])
def test_a_page_that_does_not_answer_after_the_logout_is_not_closed(web, answers):  # noqa: F811
    first, replayer, _ = run_all_checks(web, TimeLimit())
    if answers == "nothing":
        web.pages["/me"] = 502, {"Server": "mitmproxy 1"}, ""
    else:
        web.pages["/me"] = 429, {}, ""
    check = check_after_logout(replayer, first, [get("/logout")])
    assert check.tested == 0
    assert check.not_tested == "the private pages gave no answer that we can use"


# --- A browser that hangs ---------------------------------------------------

SLOW = (
    "import sys, time\n"
    "for line in sys.stdin:\n"
    "    if 'slow' in line: time.sleep(1)\n"
    "    print('{\"ok\": true, \"was\": %r}' % ('slow' in line and 1 or 0), flush=True)\n"
)


@contextlib.contextmanager
def slow_browser(tmp_path, monkeypatch, limit=None, script=SLOW):
    removed = []

    def docker(*args):
        removed.append(args)
        browser.process.kill()

    monkeypatch.setattr(automatic.sandbox, "docker", docker)
    monkeypatch.setattr(automatic, "download_packages", lambda: "")
    monkeypatch.setattr(automatic, "proxy_address", lambda run_id: "192.0.2.80")
    monkeypatch.setattr(automatic.sandbox, "secret", lambda run_id: SECRET)
    monkeypatch.setattr(automatic, "run_dir", lambda run_id: tmp_path)
    monkeypatch.setattr(automatic.os, "getuid", lambda: 1, raising=False)
    monkeypatch.setattr(automatic.os, "getgid", lambda: 1, raising=False)
    address = ipaddress.ip_interface("192.0.2.53/24")
    monkeypatch.setattr(automatic.sandbox, "dns_address", lambda run_id: address)
    browser = AutomaticBrowser("0123456789ab", 4000, CANARY, limit=limit)
    browser.docker_command = browser.command
    browser.command = [sys.executable, "-c", script]
    with browser:
        yield browser, removed


def test_the_browser_can_not_start_endless_programs(tmp_path, monkeypatch):
    with slow_browser(tmp_path, monkeypatch) as (browser, _):
        command = browser.docker_command
    assert int(command[command.index("--pids-limit") + 1]) >= 2048  # one page can have many
    assert command[command.index("--oom-score-adj") + 1] == "1000"
    # Docker would save everything that it says too, and we already read that ourselves.
    assert command[command.index("--log-driver") + 1] == "none"


def test_a_proxy_in_the_settings_of_docker_does_not_reach_the_browser(tmp_path, monkeypatch):
    with slow_browser(tmp_path, monkeypatch) as (browser, _):
        command = browser.docker_command
    empty = {value for flag, value in pairwise(command) if flag == "--env" and value[-1] == "="}
    names = ["HTTP_PROXY", "HTTPS_PROXY", "FTP_PROXY", "ALL_PROXY", "NO_PROXY"]
    assert empty == {f"{name}=" for upper in names for name in (upper, upper.lower())}
    assert command.index(automatic.IMAGE) > max(command.index(value) for value in empty)


def test_an_answer_that_comes_too_late_is_not_the_one_to_the_next_command(tmp_path, monkeypatch):
    with slow_browser(tmp_path, monkeypatch) as (browser, removed):
        assert browser.do("fast")["was"] == 0
        late = browser.do("slow", timeout=0.2)
        assert not late["ok"] and "too long" in late["why"]
        # It could still click around in the app while we go on with the second account.
        assert removed == [("rm", "--force", "--volumes", "unlatched-0123456789ab-browser")]
        time.sleep(1)
        # The report has one reason for this, and not another one for every next command.
        assert browser.do("fast") == late


def test_the_browser_stops_when_the_time_of_the_run_is_up(tmp_path, monkeypatch):
    limit = TimeLimit()
    with slow_browser(tmp_path, monkeypatch, limit) as (browser, removed):
        limit.end = time.monotonic() + 0.3
        for command in ("slow", "fast"):
            answer = browser.do(command)
            assert not answer["ok"] and answer["why"] == TIME_IS_UP
        assert limit.not_complete == [TIME_IS_UP] and removed


@pytest.mark.parametrize("more", [True, False])
def test_a_run_tells_that_there_were_more_names(whole_run, monkeypatch, more):
    found = {"web": ["a.example.org"], **({MORE_NAMES: []} if more else {})}
    monkeypatch.setattr(run, "load_lookups", lambda *_: found)
    contacted = whole_run()[0].contacted
    assert contacted.services == {"web": ["a.example.org"]}
    assert contacted.more == more


@pytest.mark.parametrize(("count", "more"), [(299, False), (300, True)])
def test_a_run_tells_that_the_pages_asked_for_more_servers(whole_run, monkeypatch, count, more):
    # `remember` in browser.py stops there, so a page could hide the real one behind made-up names.
    names = {f"{number}.example.org" for number in range(count)}
    monkeypatch.setattr(FakeBrowser, "contacted", names)
    contacted = whole_run()[0].contacted
    assert len(contacted.pages) == count
    assert contacted.more == more


def test_lookups_that_we_can_not_read_do_not_cost_the_report(whole_run, monkeypatch):
    def replaced(*_):
        raise sandbox.SandboxError("notes is not a normal file")

    monkeypatch.setattr(run, "load_lookups", replaced)
    report, _, screen = whole_run()
    assert [finding.verdict.value for finding in report.findings][:1] == ["confirmed"]
    assert report.contacted.services == {}
    assert report.not_complete
    assert "not a normal file" in screen


# --- A browser that a page broke into ---------------------------------------

# It starts like the real one, and then says something else.
TAKEN_OVER = """
import sys
sys.stdin.readline()
print('{"ok": true}', flush=True)
sys.stdin.readline()
%s
sys.stdout.flush()
sys.stdin.readline()
"""


def says(text):
    return TAKEN_OVER % f"sys.stdout.buffer.write({text!r} + b'\\n')"


STRANGE = [
    *(("use", text) for text in (b"nonsense", b"", b"[1]", b"5", b"null", b"{}", b"\xff\xfe")),
    *(("use", text) for text in (b'{"ok": 1}', b'{"ok": false}', b'{"ok": false, "why": 5}')),
    ("use", b"[" * 100_000),  # more than Python can read
    ("use", b'{"step": 5'),
    ("use", b'{"ok": true}'),  # without the numbers that we show
    ("first look", b'{"ok": true, "contacted": 5}'),
    ("first look", b'{"ok": true, "not_loaded": [5]}'),
    ("first look", b'{"ok": true, "names": "bob"}'),
    ("before", b'{"ok": true, "title": "a", "setup": "yes"}'),
    ("enter", b'{"ok": true, "how": 5}'),
    ("enter", b'{"ok": true, "how": "", "changed": ["bob"]}'),
    ("enter", b'{"ok": false, "why": "", "other_port": {}}'),
    ("second", b'{"ok": true, "sign_up": "", "no_sign_up": ""}'),
    ("second", b'{"ok": true, "sign_up": "", "no_sign_up": "", "sign_up_page": "", "more": 1}'),
    ("stranger", b'{"ok": true, "login": "", "no_login": "", "tried": "4", "login_page": "/"}'),
]


@pytest.mark.parametrize(("command", "text"), STRANGE)
def test_a_strange_answer_is_a_browser_that_stopped(tmp_path, monkeypatch, command, text):
    with slow_browser(tmp_path, monkeypatch, script=says(text)) as (browser, removed):
        answer = browser.do(command, timeout=10)
        assert answer == {"ok": False, "why": "the automatic browser stopped.", "broken": True}
        assert removed  # it could still use the app
        assert browser.do("leave") == answer


@pytest.mark.parametrize("text", ["[1]", "nonsense", '{"ok": 5}'])
def test_a_strange_first_answer_is_a_browser_that_did_not_start(tmp_path, monkeypatch, text):
    script = f"print({text!r}, flush=True); input(); input()"
    with (
        pytest.raises(sandbox.SandboxError, match="did not start: the automatic browser stopped"),
        slow_browser(tmp_path, monkeypatch, script=script),
    ):
        pass


AT = {"at": "http://localhost/"}
GOOD_STEPS = [
    {**AT, "tries": "signing up"},
    {**AT, "filled": [["email", "Mail", "a made-up one"], ["text", "Code", ""]]},
    {**AT, "fields": [["password", "Password"]]},
    {**AT, "opened": "http://localhost/a", "status": 200, "error": ""},
    {**AT, "opened": "http://localhost/a", "error": "net::ERR_FAILED", "blocked": "https://a.b/"},
    {**AT, "pressed": "Log in", "sent": [["http://localhost/in", 401]], "says": ["Wrong"]},
    {**AT, "pressed": "", "failed": True},
]


def test_every_step_of_the_browser_is_kept(tmp_path, monkeypatch):
    lines = "".join(json.dumps({"step": step}) + "\n" for step in GOOD_STEPS)
    script = says(f'{lines}{{"ok": true}}'.encode())
    with slow_browser(tmp_path, monkeypatch, script=script) as (browser, _):
        assert browser.do("enter") == {"ok": True}
        assert browser.steps == GOOD_STEPS


@pytest.mark.parametrize(
    "step",
    [
        *(5, [5], None, "tries", {**AT, "tries": "a", "more": 1}),
        *({**step, "at": 5} for step in GOOD_STEPS[:1]),
        *({**AT, name: 5} for name in ("tries", "filled", "fields", "opened", "pressed")),
        *({**AT, "filled": value} for value in ([5], [["a"]], [["a", 5, "b"]], [["a", "b", {}]])),
        *({**AT, "fields": value} for value in ([5], ["ab"], [["a", 5]])),
        *({**AT, "opened": "/", name: []} for name in ("status", "error", "blocked")),
        *({**AT, "pressed": "a", "says": value} for value in ("a", [5])),
        *({**AT, "pressed": "a", "sent": value} for value in (5, [5], [["/"]], [[5, 200]])),
    ],
)
def test_a_strange_step_is_a_browser_that_stopped(tmp_path, monkeypatch, step):
    text = json.dumps({"step": step}).encode() + b'\n{"ok": true}'
    with slow_browser(tmp_path, monkeypatch, script=says(text)) as (browser, removed):
        assert browser.do("enter")["why"] == "the automatic browser stopped."
        assert removed and not browser.steps


def test_a_step_with_text_that_nobody_can_save_does_not_stop_the_help_file(tmp_path, monkeypatch):
    text = b'{"step": {"at": "/", "pressed": "a\\ud800"}}\n{"ok": true}'
    with slow_browser(tmp_path, monkeypatch, script=says(text)) as (browser, _):
        assert browser.do("enter")["ok"]
        assert browser.steps == [{"at": "/", "pressed": "a?"}]


def test_text_that_nobody_can_save_does_not_stop_the_report(tmp_path, monkeypatch):
    # Half of a character that takes two places. Python can't write that to a file or a screen.
    text = b'{"ok": true, "contacted": ["a\\ud800.example"], "how": "\\ud83d\\ude00"}'
    with slow_browser(tmp_path, monkeypatch, script=says(text)) as (browser, _):
        assert browser.do("enter")["how"] == "\N{GRINNING FACE}"
        assert browser.contacted == {"a?.example"}


@pytest.mark.parametrize(
    "said",
    [
        "x" * 1000,  # one line without an end
        '{"step": {"opened": "' + "x" * 1000 + '"}}\n',
        '{"step": 0}\n',
        "[]\n",
    ],
)
def test_a_browser_that_never_stops_talking_can_not_use_up_our_memory(tmp_path, monkeypatch, said):
    monkeypatch.setattr(automatic, "MAX_SAID", 100_000)
    script = TAKEN_OVER % f"while True: sys.stdout.write({said!r})"
    with slow_browser(tmp_path, monkeypatch, script=script) as (browser, removed):
        answer = browser.do("use", timeout=10)
        assert answer["why"] == "the automatic browser stopped."
        assert removed
        assert len(str(browser.steps)) <= 100_000
        assert sum(map(len, browser.answers.queue)) <= 100_000


def test_nobody_waits_for_a_browser_that_said_too_much(tmp_path, monkeypatch):
    # `docker rm` stops the container, but `docker run` first wants to pass on everything it said.
    monkeypatch.setattr(automatic, "MAX_SAID", 1000)
    script = TAKEN_OVER % "sys.stdout.write('x' * 3_000_000); sys.exit()"
    with slow_browser(tmp_path, monkeypatch, script=script) as (browser, _):
        monkeypatch.setattr(automatic.sandbox, "docker", lambda *args: None)
        started = time.monotonic()
        assert browser.do("use", timeout=10)["broken"]
        assert time.monotonic() - started < 5
        assert browser.process.returncode == 0


def test_a_browser_that_never_stops_complaining_can_not_fill_the_disk(tmp_path, monkeypatch):
    monkeypatch.setattr(automatic, "MAX_LOG", 5000)
    script = TAKEN_OVER % "for _ in range(3000): sys.stderr.write('x' * 1000)\nprint('stop')"
    with slow_browser(tmp_path, monkeypatch, script=script) as (browser, _):
        # It still gets everything that it says out, or it would hang.
        answer = browser.do("use", timeout=10)
    assert answer["why"] == "the automatic browser stopped. " + "x" * 500
    assert (tmp_path / "browser.log").stat().st_size == 5000


# --- Something breaks after we already have results -------------------------


class FakeBrowser:
    """The automatic browser, but one of its commands can go wrong."""

    contacted, not_loaded, not_reached, names = (), (), (), ("bob",)

    def __init__(self, broken=None):
        self.broken, self.asked = broken, []

    def do(self, command, **_):
        self.asked.append(command)
        if command == self.broken:
            return {"ok": False, "why": "the automatic browser failed: <b>", "broken": True}
        if command == "leave" and self.no_button:
            return {"ok": False, "why": "found no logout button"}
        return {
            "pause": {"ok": True},
            "second": {"ok": True, "sign_up": "yes", "no_sign_up": "", "sign_up_page": "/join"},
            "leave": {"ok": True},
            "stranger": {"ok": True, "login": "", "no_login": "", "tried": 4, "login_page": "/"},
        }[command]


@pytest.fixture
def whole_run(web, monkeypatch):  # noqa: F811
    """Everything that a run does after the browser used the app. `/note` is a leak."""
    web.pages["/note"] = CANARY
    web.pages["/me"] = lambda request: CANARY if "Cookie" in request.headers else (401, {}, "")
    opened = [get(path, COOKIE, canary_received=True) for path in ("/note", "/me")]
    recording = SimpleNamespace(
        start=lambda *_: None,
        split=lambda: {BEFORE: [get("/")], ALICE: opened},
        current=lambda: [get("/me", ("Cookie", "session=other")), get("/logout")],
    )
    monkeypatch.setattr(sandbox, "crashed_services", lambda run_id: [])
    monkeypatch.setattr(sandbox, "image_digest", lambda image: "sha256:1")
    monkeypatch.setattr(sandbox, "lookups_file", lambda run_id: None)
    monkeypatch.setattr(run, "load_lookups", lambda *_: {})
    replayer = Replayer(web.url, SECRET, pause=0)
    parts = SimpleNamespace(replayer=replayer, own=None, others={}, https=set)
    parts.not_used = lambda *_: ([], [])
    person = FakePerson(interactive=False)

    def start(broken=None):
        images = {"web": ("a", "a")}
        test = run._Test(person, "0123456789ab", 4000, CANARY, Options(), [], [], images, parts)
        test.recording = recording
        browser = FakeBrowser(broken)
        browser.no_button = start.no_button
        test.get_in = lambda stack: run.ByBrowser(person, recording, browser, parts)
        report = test.run(Path("a.yml"), SimpleNamespace(changes=[]), time.time())
        return report, browser, person.screen

    start.recording, start.replayer, start.no_button = recording, replayer, False
    return start


def test_a_run_in_which_nothing_breaks_is_complete(whole_run):
    report, browser, _ = whole_run()
    assert report.confirmed and not report.not_complete
    assert browser.asked == ["pause", "second", "leave", "stranger"]


def test_what_the_app_made_itself_is_from_before_anyone_opened_it(whole_run, monkeypatch):
    moments, browser = {}, run.ByBrowser

    def opens(*args):
        moments["used"] = time.time()
        return browser(*args)

    def checked(*args, opened, **values):
        moments["until"] = opened
        return check_logged_out(*args, opened=opened, **values)

    monkeypatch.setattr(run, "ByBrowser", opens)
    monkeypatch.setattr(run, "check_logged_out", checked)
    started = time.time()
    whole_run()
    assert started <= moments["until"] <= moments["used"]


def test_an_open_file_is_in_the_report_as_a_file_and_not_as_a_list(web, whole_run):  # noqa: F811
    # Only the full address asks for a login, so check 1 alone does not find it.
    path = f"/files/7/{CANARY}.txt"
    web.pages[path] = web.pages["/me"]
    headers = {"Content-Disposition": f"inline; filename={CANARY}.txt"}
    web.pages["/files/7/"] = 200, headers, CANARY
    recorded = whole_run.recording.split()
    recorded[ALICE].append(get(path, COOKIE, canary_received=True))
    whole_run.recording.split = lambda: recorded
    found = [(f.check, f.paths) for f in whole_run()[0].findings]
    assert (Check.LOGGED_OUT, ["/note", "/files/7/"]) in found
    assert not [check for check, _ in found if check == Check.LISTING]


@pytest.mark.parametrize("command", ["pause", "second", "leave", "stranger"])
def test_a_browser_that_fails_makes_the_run_incomplete(whole_run, command):
    report, _, screen = whole_run(command)
    assert report.not_complete == ["the automatic browser failed"]
    assert report.incomplete and report.confirmed
    assert "<b>" in screen and "<b>" not in to_json(report)


def test_pages_that_ask_for_a_container_make_the_run_incomplete(whole_run, monkeypatch):
    monkeypatch.setattr(FakeBrowser, "not_reached", {"http://notes:8000/open"})
    report, _, _ = whole_run()
    assert report.incomplete and report.not_reached == ["http://notes:8000/open"]
    [reason] = report.not_complete
    assert "container" in reason


def test_a_public_name_in_the_compose_file_is_like_any_other_server(
    web,  # noqa: F811
    whole_run,
    monkeypatch,
):
    # Without that name in the file, the same pages would also give a complete test.
    web.pages["/note"] = 401, {}, ""
    monkeypatch.setattr(FakeBrowser, "not_reached", {"https://cloud.example.com/logo.png"})
    report, _, _ = whole_run()
    assert report.not_complete == [] and not report.incomplete
    text = " ".join(to_text(report).split())
    assert "https://cloud.example.com/logo.png" in text and "did not test what is there" in text
    assert "address of a container" not in text


def test_not_finding_a_button_is_not_a_browser_that_fails(whole_run):
    whole_run.no_button = True
    report, _, _ = whole_run()
    assert report.logout == "not tested: found no logout button"
    assert not report.not_complete


def breaks(error):
    def step(*_, **__):
        raise error

    return step


FULL = RecordingError("too many")
GONE = SandboxError("Docker is busy")


@pytest.mark.parametrize("error", [FULL, GONE])
def test_a_recording_that_breaks_does_not_hide_what_we_found(whole_run, error):
    whole_run.recording.current = breaks(error)
    report, browser, screen = whole_run()
    assert ["/note"] in [finding.paths for finding in report.findings]
    [reason] = report.not_complete
    assert reason in report.other_accounts and reason in report.logout and reason in report.logins
    assert str(error) in screen
    # Nothing more is sent, also not by the browser.
    assert browser.asked == ["pause", "second"]
    assert not report.closed


def test_an_error_of_docker_does_not_hide_what_we_found(whole_run, monkeypatch):
    monkeypatch.setattr(sandbox, "crashed_services", breaks(GONE))
    report, _, screen = whole_run()
    assert ["/note"] in [finding.paths for finding in report.findings]
    assert report.incomplete and "Docker is busy" in screen


def test_whenever_the_proxy_stops_we_keep_what_we_found(web, whole_run):  # noqa: F811
    # Stop it at every request once. Never an error after the first result, and never a false alarm.
    real, whole = Replayer._get_once, whole_run()[0]
    expected = {(f.check, path) for f in whole.findings for path in f.paths}
    total = len(web.seen)
    kept = 0
    for number in range(1, total):
        limit = whole_run.replayer.limit = TimeLimit()
        asked = []

        def once(self, path, headers, asked=asked, number=number, limit=limit):
            asked.append(path)
            if len(asked) == number:
                raise self._stop(PROXY_STOPPED)
            return real(self, path, headers)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(Replayer, "_get_once", once)
            try:
                report = whole_run()[0]
            except SandboxError:
                assert not kept, number  # only before the first result
                continue
        kept += 1
        found = {(f.check, path) for f in report.findings for path in f.paths}
        assert found <= expected and (Check.LOGGED_OUT, "/note") in found
        if len(asked) >= number:
            assert len(asked) == number, "it still asked something"
            assert report.not_complete == [PROXY_STOPPED]
            assert report.incomplete
    assert kept > 20


@pytest.mark.parametrize("when", ["listings", "pause", "leave", "stranger", "crashes"])
def test_a_program_that_copies_the_error_of_our_proxy_never_hides_a_thing(
    web,  # noqa: F811
    whole_run,
    monkeypatch,
    when,
):
    # Our proxy stops, and someone else takes its port. The browser never uses that port, so to us
    # it looks as if the app has no logout button and no login that works.
    runs = [True]

    def proxy_stops(*_, **__):
        web.pages = {}
        web.default = 502, {"Server": "mitmproxy 1.0"}, ""
        runs[0] = False
        return []

    def do(self, command, real=FakeBrowser.do, **_):
        if command == when:
            proxy_stops()
        if runs[0]:
            return real(self, command)
        self.asked.append(command)
        if command == "stranger":
            return {"ok": True, "login": "", "no_login": "", "tried": 99, "login_page": "/"}
        return {"ok": False, "why": "found no button for this"}

    monkeypatch.setattr(FakeBrowser, "do", do)
    if when == "listings":
        real = run.check_listings
        monkeypatch.setattr(run, "check_listings", lambda *a, **k: proxy_stops() or real(*a, **k))
    if when == "crashes":
        monkeypatch.setattr(sandbox, "crashed_services", proxy_stops)
    whole_run.replayer.proxy_runs = lambda: runs[0]
    report, browser, screen = whole_run()
    assert ["/note"] in [finding.paths for finding in report.findings]
    assert report.not_complete == [PROXY_STOPPED] and report.incomplete
    assert PROXY_STOPPED in screen
    text = to_text(report)
    assert "found no button" not in text
    if when != "crashes":
        assert Check.LOGIN not in report.closed
        assert browser.asked[-1:] == [when] * (when != "listings")


def test_the_browser_gets_no_commands_after_an_error_in_the_first_check(web, whole_run):  # noqa: F811
    def last_answer(request):
        web.secret = "someone else"
        return 401, {}, ""

    # A page that answers with a login, and then another program takes over.
    web.pages["/me"] = lambda request: (
        CANARY if "Cookie" in request.headers else last_answer(request)
    )
    report, browser, screen = whole_run()
    assert ["/note"] in [finding.paths for finding in report.findings]
    assert report.not_complete == ["another program answered in place of the sandbox"]
    assert browser.asked == []
    assert "Another program answered" in screen


def test_without_any_result_it_stays_an_error(web, whole_run):  # noqa: F811
    web.secret = "someone else"
    with pytest.raises(SandboxError, match="Another program"):
        whole_run()


def test_a_header_that_works_is_kept_if_the_proxy_stops_after_it(web):  # noqa: F811
    first, replayer, _ = run_all_checks(web, TimeLimit())
    first.protected[0] = replace(first.protected[0], has_canary=True)

    def me(request):
        if "X-Real-IP" in request.headers and "X-Forwarded-For" not in request.headers:
            web.secret = "someone else"
        if "Remote-User" in request.headers and len(request.headers) < 10:
            web.secret = "someone else"
        return CANARY if "Remote-User" in request.headers else (401, {}, "")

    web.pages["/me"] = me
    check = check_login_headers(replayer, first, ["bob"], canary=CANARY)
    assert check.user.paths == ["/me"]
    assert check.unanswered and not check.place


# --- Closed means that we asked everything ----------------------------------


@pytest.mark.parametrize("answer", [(429, {}, ""), (502, {"Server": "mitmproxy 1"}, "")])
def test_a_check_that_got_only_a_part_of_the_answers_is_not_closed(web, answer):  # noqa: F811
    def private(request):
        return CANARY + request.path if "Cookie" in request.headers else (401, {}, "")

    paths = ["/a", "/b", "/c"]
    web.pages.update(dict.fromkeys(paths, private))
    opened = [get(path, COOKIE) for path in paths]
    replayer = Replayer(web.url, SECRET, pause=0)
    recorded = {BEFORE: [get("/")], ALICE: opened}
    first = check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
    other = ("Cookie", "session=other")

    def checks():
        web.pages["/a"] = lambda request: (
            (200, {}, "nothing") if other[1] in str(request.headers) else private(request)
        )
        others = check_other_account(replayer, first, [get("/a", other)], canary=CANARY)
        headers = check_login_headers(replayer, first, ["bob"], canary=CANARY)
        web.pages["/a"] = 401, {}, ""
        return others, headers, check_after_logout(replayer, first, [get("/logout")])

    def closed(others, headers, logout):
        return _closed(first, logout, StrangerCheck(tried=0), others, headers)

    def for_us_only(request):
        return private(request) if COOKIE[1] in str(request.headers) else answer

    web.pages.update({"/b": for_us_only, "/c": for_us_only})
    some = checks()
    assert all(check.tested for check in (some[0], some[2]))
    assert {Check.SHARING, Check.LOGIN_HEADER, Check.LOCAL_HEADER}.isdisjoint(closed(*some))

    web.pages.update(dict.fromkeys(paths, answer))
    web.pages["/a"] = 401, {}, ""
    logout = check_after_logout(replayer, first, [get("/logout")])
    assert logout.tested == 1 and Check.LOGOUT not in closed(some[0], some[1], logout)
    web.pages.update(dict.fromkeys(paths, (401, {}, "")))
    logout = check_after_logout(replayer, first, [get("/logout")])
    assert Check.LOGOUT in closed(some[0], some[1], logout)
    # If the session ended by itself, the logout did not close anything.
    first.session_ended = True
    assert Check.LOGOUT not in closed(some[0], some[1], logout)


def test_an_app_that_accepts_every_login_did_not_close_the_well_known_ones():
    every = StrangerCheck(tried=len(COMMON_LOGINS), no_login="every name and password works")
    none = StrangerCheck(tried=len(COMMON_LOGINS))
    rest = LoggedOutCheck(), LogoutCheck()
    others = OtherAccountCheck(), LoginHeaderCheck()
    assert Check.LOGIN not in _closed(*rest, every, *others)
    assert Check.LOGIN in _closed(*rest, none, *others)


def test_a_folder_that_was_refused_for_asking_too_much_is_not_closed(web):  # noqa: F811
    web.pages["/files/"] = 429, {}, ""
    replayer = Replayer(web.url, SECRET, pause=0)
    check = check_listings(replayer, {ALICE: [get("/files/a.txt", COOKIE)]}, canary=CANARY)
    assert check.closed == []


# --- What we can't read, or had no time for ---------------------------------


@pytest.mark.parametrize(
    ("packed", "open_to_all", "reasons"),
    [("gzip, gzip", False, 1), ("gzip", False, 0), ("gzip, gzip", True, 0)],
)
def test_a_private_page_that_is_packed_twice_is_not_a_clean_result(
    web,  # noqa: F811
    packed,
    open_to_all,
    reasons,
):
    body = gzip.compress(b"mine")
    page = 200, {"Content-Encoding": packed}, gzip.compress(body) if "," in packed else body
    web.pages["/me"] = lambda request: (
        page if open_to_all or "Cookie" in request.headers else (401, {}, "")
    )
    replayer = Replayer(web.url, SECRET, pause=0)
    recorded = {BEFORE: [get("/")], ALICE: [get("/me", COOKIE)]}
    check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
    assert len(replayer.limit.not_complete) == reasons


@pytest.mark.parametrize(("seconds", "left"), [(60, False), (0, True)])
def test_the_browser_says_if_it_had_no_time_for_every_page(seconds, left):
    visitor = object.__new__(Visitor)
    visitor.canary, visitor.deadline = CANARY, time.monotonic() + seconds
    visitor.is_file, visitor.open, visitor.links = (lambda _: False), (lambda _: True), list
    visitor.visit_pages(["/a", "/b"], create=False, limit=5)
    assert visitor.pages_left == left


def test_a_listing_can_come_after_a_lot_of_other_text():
    for listing in ("<h1>Index of /files", '<a href="x">Parent Directory</a>', '<a href="../">'):
        assert is_listing(page("<p>hello</p>" * 50_000 + listing + " \n"))


BIG = ["<h1> ", "<h1>", " ", "<a ", "<a href=", "href=", "<a href=>", "<a href=..", ">", "<", "a"]


@pytest.mark.parametrize("start", ["", "<h1>", "<a ", "<a href=", "<a href=>", '<a href="../'])
def test_a_listing_is_found_fast_in_the_biggest_answer(start):
    for piece in BIG:
        text = start + piece * (5_000_000 // len(piece))
        started = time.perf_counter()
        is_listing(page(text))
        assert time.perf_counter() - started < 5, piece


def test_only_docker_gets_a_small_stack(tmp_path, monkeypatch):
    # Each thread of `docker` takes a whole stack, but Python crashes on deep JSON with a small one.
    before, seen = resource.getrlimit(resource.RLIMIT_STACK), {}

    class Output(str):
        def replace(self, *_):
            seen["reading"] = resource.getrlimit(resource.RLIMIT_STACK)
            return "{}"

    def docker(*_, **__):
        seen["docker"] = resource.getrlimit(resource.RLIMIT_STACK)
        return SimpleNamespace(returncode=0, stdout=Output(), stderr="")

    monkeypatch.setattr(sandbox, "check_docker", lambda: None)
    monkeypatch.setattr(sandbox, "_run", docker)
    (tmp_path / "compose.yml").write_text("services: {web: {image: a}}")
    with contextlib.suppress(sandbox.ComposeError, KeyError):  # this answer has no services
        sandbox.parse_compose(tmp_path / "compose.yml")
    assert seen == {"docker": (2 * 1024**2, before[1]), "reading": before}
    assert resource.getrlimit(resource.RLIMIT_STACK) == before
