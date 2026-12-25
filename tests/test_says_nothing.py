"""An answer that says nothing about the page: no answer, "too many requests", or a broken app.

It never proves that a page is closed, and it never makes one a leak.
"""

import time

import pytest
from test_replay import ALICE, BEFORE, CANARY, COOKIE, SECRET, App, check, get, verdicts

from unlatched.classify import Verdict
from unlatched.record import Exchange
from unlatched.replay import (
    Replayer,
    check_after_logout,
    check_listings,
    check_logged_out,
    check_login_headers,
    check_other_account,
    check_well_known,
)

LOGOUT = Exchange(started=31, method="POST", path="/logout", status=302)
BOB = "Cookie", "session=s2"
REFUSED = 401, {}, "log in first"
NOTHING = [
    (502, {"Server": "mitmproxy 1"}, ""),
    (429, {}, "slow down"),
    (500, {}, "error"),
    (503, {}, "busy"),
]
BROKEN = NOTHING[2:]


@pytest.fixture
def web():
    app = App()
    app.pages = {"/": page("welcome alice", "welcome bob"), "/notes/1": page(f"note {CANARY}")}
    yield app
    app.server.shutdown()
    app.server.server_close()


def page(alice, bob=REFUSED, stranger=REFUSED):
    def answer(request):
        cookie = request.headers.get("Cookie", "")
        return alice if "session=s1" in cookie else bob if "session=s2" in cookie else stranger

    return answer


def lost(answer, times=1):
    """Lose this many answers. One 502 of our proxy or one 429 is asked again right away."""
    return [answer] * times * {502: 3, 429: 2}.get(answer[0], 1)


def first_check(web, *paths, **options):
    replayer = Replayer(web.url, SECRET, pause=0, **options)
    recorded = {BEFORE: [], ALICE: [get(path, COOKIE) for path in paths]}
    return replayer, check_logged_out(replayer, recorded, canary=CANARY, started=time.time())


def as_bob(replayer, first):
    return check_other_account(replayer, first, [get("/", BOB, started=21)], canary=CANARY)


def headers(replayer, first):
    return check_login_headers(replayer, first, ["bob"], canary=CANARY)


# --- It is not closed -------------------------------------------------------


@pytest.mark.parametrize("answer", BROKEN)
def test_a_broken_app_did_not_end_the_session(web, answer):
    replayer, first = first_check(web, "/", "/notes/1")
    web.pages = {"/": answer, "/notes/1": answer}
    logout = check_after_logout(replayer, first, [LOGOUT])
    assert (logout.tested, logout.unanswered) == (0, 2)
    assert logout.not_tested == "the private pages did not answer"
    web.pages["/"] = REFUSED
    logout = check_after_logout(replayer, first, [LOGOUT])
    assert (logout.tested, logout.unanswered, logout.not_tested) == (1, 1, None)


@pytest.mark.parametrize("answer", BROKEN)
def test_a_broken_app_did_not_refuse_the_headers(web, answer):
    replayer, first = first_check(web, "/notes/1")
    web.pages["/notes/1"] = answer
    result = headers(replayer, first)
    assert (result.tried, result.unanswered) == (0, 1)
    assert result.not_tested == "the private pages did not answer like before"


@pytest.mark.parametrize("answer", NOTHING)
def test_a_broken_page_is_not_closed_for_another_account(web, answer):
    web.pages["/notes/1"] = page(f"note {CANARY}", answer)
    result = as_bob(*first_check(web, "/", "/notes/1"))
    assert (result.tested, result.unanswered, result.closed) == (0, 1, [])
    assert result.not_tested == "the private pages did not answer"


@pytest.mark.parametrize("answer", NOTHING)
def test_a_session_is_only_proven_by_what_a_stranger_really_gets(web, answer):
    # Everyone gets the same page now, but for a stranger we did not see that.
    replayer, first = first_check(web, "/", "/notes/1")
    web.pages["/"] = page("welcome alice", "please log in", answer)
    assert "session of the second account" in as_bob(replayer, first).not_tested


@pytest.mark.parametrize("answer", NOTHING)
def test_a_folder_and_a_well_known_address_that_are_broken_are_not_closed(web, answer):
    web.pages |= {"/files/": answer, "/metrics": answer}
    replayer = Replayer(web.url, SECRET, pause=0)
    recorded = {BEFORE: [], ALICE: [get("/files/a.txt", COOKIE)]}
    assert check_listings(replayer, recorded, canary=CANARY).closed == []
    result = check_well_known(replayer, recorded, {})
    assert "/metrics" not in result.closed and "/.env" in result.closed
    assert result.asked == 12


@pytest.mark.parametrize("answer", NOTHING)
def test_a_page_that_stopped_working_for_its_own_account_says_so(web, answer):
    replayer, first = first_check(web, "/", "/notes/1")
    web.pages["/notes/1"] = answer
    result = as_bob(replayer, first)
    assert (result.tested, result.unanswered) == (0, 1)
    assert result.not_tested == "the private pages did not answer"


def test_too_many_requests_is_never_a_finding(web):
    web.pages["/notes/1"] = page(CANARY, (429, {}, f"wait before you open {CANARY}"))
    assert as_bob(*first_check(web, "/", "/notes/1")).results == []


def test_our_text_on_an_error_page_is_still_a_leak(web):
    web.pages["/notes/1"] = page(CANARY, (500, {}, f"debug: {CANARY}"))
    replayer, first = first_check(web, "/", "/notes/1")
    assert [r.verdict for r in as_bob(replayer, first).results] == [Verdict.CONFIRMED]
    web.pages["/notes/1"] = lambda r: (
        (500, {}, f"debug: {CANARY}") if "Remote-User" in r.headers else REFUSED
    )
    assert headers(replayer, first).user.paths == ["/notes/1"]


# --- Our text in the address ------------------------------------------------

SEARCH = f"/search?q={CANARY}"


def search(made_up, found=lambda request: f"nothing for {request.path.partition('=')[2]}"):
    """Repeat the address. `made_up` has the answers for our made-up names, one after the other."""

    def answer(request):
        if CANARY in request.path:
            return page(f"1 result: {CANARY}", found(request), found(request))(request)
        # Not for the other addresses that we ask, such as a page that doesn't exist.
        return made_up.pop(0) if made_up and "unlatched-" in request.path else found(request)

    return answer


@pytest.mark.parametrize("answer", NOTHING)
@pytest.mark.parametrize("place", [0, 1])
def test_a_repeated_address_is_no_leak_if_one_answer_is_lost(web, answer, place):
    web.default = search(["nothing for unlatched-00000000"] * place + lost(answer))
    assert verdicts(check(web, [get(SEARCH, COOKIE)])) == {SEARCH: Verdict.REVIEW}


@pytest.mark.parametrize("answer", NOTHING)
def test_an_app_that_breaks_for_a_moment_gives_no_leak(web, answer):
    web.default = search(lost(answer, 2))
    assert verdicts(check(web, [get(SEARCH, COOKIE)])) == {SEARCH: Verdict.REVIEW}


def test_an_app_that_breaks_after_the_first_answer_gives_no_leak(web):
    asked = []

    def answer(request):
        if "Cookie" in request.headers or "/search" not in request.path:
            return search([])(request)
        asked.append(request.path)
        return search([])(request) if len(asked) == 1 else (500, {}, "error")

    web.default = answer
    assert verdicts(check(web, [get(SEARCH, COOKIE)])) == {SEARCH: Verdict.REVIEW}
    assert len(asked) == 4


def test_a_file_is_a_leak_although_the_app_breaks_on_a_made_up_name(web):
    # Every other name is an error, every time. So this one is not only a repeated address.
    path = f"/files/{CANARY}.txt"
    web.default = lambda request: CANARY if request.path == path else (500, {}, "no such file")
    assert verdicts(check(web, [get(path, COOKIE)])) == {path: Verdict.CONFIRMED}


@pytest.mark.parametrize("answer", NOTHING)
def test_a_lost_answer_gives_no_leak_in_the_other_checks(web, answer):
    replayer, first = first_check(web, "/")
    refuse = lambda request: REFUSED if "Cookie" not in request.headers else None  # noqa: E731
    web.default = lambda request: refuse(request) or search([])(request)
    first = first_check(web, "/", SEARCH)[1]
    assert [p.path for p in first.protected] == ["/", SEARCH]
    broken = search(lost(answer, 2))
    web.default = lambda request: refuse(request) or broken(request)
    result = as_bob(replayer, first)
    assert (result.results, result.closed, result.unanswered) == ([], [], 1)
    broken = search(lost(answer, 2))
    web.default = lambda r: broken(r) if "Remote-User" in r.headers else REFUSED
    result = headers(replayer, first)
    assert (result.user, result.unanswered) == (None, 1)
