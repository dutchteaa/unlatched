"""An app can try to keep a run busy forever, on purpose or not."""

import contextlib
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest
from conftest import FakePerson
from test_replay import ALICE, BEFORE, CANARY, COOKIE, SECRET, get, web  # noqa: F401

from unlatched import automatic
from unlatched.automatic import AutomaticBrowser, code_files_from_logs, logins_from_logs
from unlatched.classify import Answer, is_listing, same_page
from unlatched.compose import local_address
from unlatched.record import LOGGED_IN, Phase
from unlatched.replay import (
    TIME_IS_UP,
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
from unlatched.run import ByHand, Recording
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
    assert limit.cut_short
    # We never looked for private pages, so we can't say that there are none.
    assert check_after_logout(replayer, first, [get("/logout")]).not_tested == TIME_IS_UP
    assert check_login_headers(replayer, first, ["bob"], canary=CANARY).not_tested == TIME_IS_UP


def test_what_was_not_reached_is_not_called_closed(web):  # noqa: F811
    limit = TimeLimit()
    first, replayer, others = run_all_checks(web, limit)
    assert first.private and first.protected and all(others[1:])
    assert not limit.cut_short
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
    assert limit.cut_short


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
    assert check.not_tested == "the private pages did not answer"


# --- A browser that hangs ---------------------------------------------------

SLOW = (
    "import sys, time\n"
    "for line in sys.stdin:\n"
    "    if 'slow' in line: time.sleep(1)\n"
    "    print('{\"ok\": true, \"was\": %r}' % ('slow' in line and 1 or 0), flush=True)\n"
)


@contextlib.contextmanager
def slow_browser(tmp_path, monkeypatch, limit=None):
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
    address = SimpleNamespace(ip="192.0.2.53")
    monkeypatch.setattr(automatic.sandbox, "dns_address", lambda run_id: address)
    browser = AutomaticBrowser("0123456789ab", 4000, CANARY, limit=limit)
    browser.docker_command = browser.command
    browser.command = [sys.executable, "-c", SLOW]
    with browser:
        yield browser, removed


def test_the_browser_can_not_start_endless_programs(tmp_path, monkeypatch):
    with slow_browser(tmp_path, monkeypatch) as (browser, _):
        command = browser.docker_command
    assert int(command[command.index("--pids-limit") + 1]) >= 2048  # one page can have many


def test_an_answer_that_comes_too_late_is_not_the_one_to_the_next_command(tmp_path, monkeypatch):
    with slow_browser(tmp_path, monkeypatch) as (browser, removed):
        assert browser.do("fast")["was"] == 0
        late = browser.do("slow", timeout=0.2)
        assert not late["ok"] and "too long" in late["why"]
        # It could still click around in the app while we go on with the second account.
        assert removed == [("rm", "--force", "--volumes", "unlatched-0123456789ab-browser")]
        time.sleep(1)
        assert not browser.do("fast")["ok"]


def test_the_browser_stops_when_the_time_of_the_run_is_up(tmp_path, monkeypatch):
    limit = TimeLimit()
    with slow_browser(tmp_path, monkeypatch, limit) as (browser, removed):
        limit.end = time.monotonic() + 0.3
        for command in ("slow", "fast"):
            assert browser.do(command) == {"ok": False, "why": TIME_IS_UP}
        assert limit.cut_short and removed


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
