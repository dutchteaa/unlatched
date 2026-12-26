"""An answer that says nothing about the page: no answer, "too many requests", or a broken app.

It never proves that a page is closed, and it never makes one a leak.
"""

import gzip
import time

import pytest
from test_limits import FakeBrowser, whole_run  # noqa: F401
from test_replay import ALICE, BEFORE, CANARY, COOKIE, SECRET, App, check, get, verdicts

from unlatched import run
from unlatched.browser import REFUSED as REFUSED_SIGN_UP
from unlatched.classify import Verdict
from unlatched.compare import Check
from unlatched.record import SIGNING_IN, Exchange, Phase
from unlatched.replay import (
    APP_REFUSES,
    APP_SILENT,
    NO_USE,
    UNREADABLE,
    Replayer,
    check_after_logout,
    check_listings,
    check_logged_out,
    check_login_headers,
    check_not_banned,
    check_other_account,
    check_still_there,
    check_well_known,
    look_again,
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
    """Lose this many answers. We ask again by ourselves: twice after a 502 of our proxy."""
    return [answer] * times * (3 if answer[0] == 502 else 2)


def first_check(web, *paths, **options):
    replayer = Replayer(web.url, SECRET, pause=0, **options)
    recorded = {BEFORE: [], ALICE: [get(path, COOKIE) for path in paths]}
    return replayer, check_logged_out(replayer, recorded, canary=CANARY, started=time.time())


def as_bob(replayer, first):
    return check_other_account(replayer, first, [get("/", BOB, started=21)], canary=CANARY)


def headers(replayer, first):
    return check_login_headers(replayer, first, ["bob"], canary=CANARY)


# --- One bad moment ---------------------------------------------------------


@pytest.mark.parametrize("answer", BROKEN)
def test_an_error_that_is_gone_a_moment_later_is_nothing(web, answer):
    for path in ("/", "/notes/1"):
        real, left = web.pages[path], [answer]
        web.pages[path] = lambda r, real=real, left=left: (
            left.pop() if left and "Cookie" not in r.headers else real(r)
        )
    assert set(verdicts(first_check(web, "/", "/notes/1")[1]).values()) == {Verdict.PROTECTED}


@pytest.mark.parametrize("answer", BROKEN)
def test_an_error_that_stays_is_asked_twice_and_still_shown(web, answer):
    web.pages["/notes/1"] = page("mine", stranger=answer)
    assert verdicts(first_check(web, "/notes/1")[1]) == {"/notes/1": Verdict.REVIEW}
    asked = [headers for headers in web.headers_for("/notes/1") if "cookie" not in headers]
    assert len(asked) == 2


@pytest.mark.parametrize("answer", BROKEN)
def test_an_app_that_breaks_in_between_gives_nothing_to_review(web, answer):
    asked = []

    def breaks(request):
        asked.append(request)
        return "mine" if len(asked) == 1 else answer

    web.pages["/notes/1"] = breaks
    assert verdicts(first_check(web, "/notes/1")[1]) == {"/notes/1": Verdict.SKIPPED}
    # But our text on an error page is a leak, also if the app is broken now.
    asked.clear()
    answer = (answer[0], {}, f"debug: {CANARY}")
    assert verdicts(first_check(web, "/notes/1")[1]) == {"/notes/1": Verdict.CONFIRMED}


# --- It is not closed -------------------------------------------------------


@pytest.mark.parametrize("answer", BROKEN)
def test_a_broken_app_did_not_end_the_session(web, answer):
    replayer, first = first_check(web, "/", "/notes/1")
    web.pages = {"/": answer, "/notes/1": answer}
    logout = check_after_logout(replayer, first, [LOGOUT])
    assert (logout.tested, logout.unanswered) == (0, 2)
    assert logout.not_tested == NO_USE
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
    assert result.not_tested == NO_USE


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
    assert result.not_tested == NO_USE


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


# --- An app that stops ------------------------------------------------------


@pytest.mark.parametrize("answer", NOTHING)
def test_an_app_that_stopped_answering_makes_the_run_incomplete(web, answer):
    replayer, first = first_check(web, "/", "/notes/1")
    look_again(replayer, first)
    check_still_there(replayer, first)
    assert replayer.limit.not_complete == []
    web.pages, web.default = {}, answer
    look_again(replayer, first)
    assert replayer.limit.not_complete == [APP_SILENT]
    replayer.limit.not_complete.clear()
    check_still_there(replayer, first)
    assert replayer.limit.not_complete == [APP_SILENT]


def test_an_app_without_its_database_can_still_refuse_strangers(web):
    replayer, first = first_check(web, "/", "/notes/1")
    web.pages = dict.fromkeys(web.pages, page((500, {}, "no database")))
    look_again(replayer, first)
    assert replayer.limit.not_complete == [APP_SILENT]


@pytest.mark.parametrize("answer", NOTHING)
def test_one_lost_answer_is_not_an_app_that_stopped(web, answer):
    replayer, first = first_check(web, "/notes/1")
    real, left = web.pages["/notes/1"], []
    web.pages["/notes/1"] = lambda request: left.pop() if left else real(request)
    for ask in (look_again, check_still_there):
        left[:] = lost(answer)
        ask(replayer, first)
        assert not left
    assert replayer.limit.not_complete == []


@pytest.mark.parametrize("answer", NOTHING)
def test_a_lost_answer_does_not_mean_that_the_session_ended(web, answer):
    replayer, first = first_check(web, "/", "/notes/1")
    real, web.pages["/notes/1"] = web.pages["/notes/1"], answer
    look_again(replayer, first)
    assert not first.session_ended
    # The same at the end of the first check, where we ask for each private page once more.
    asked = []

    def second_time(request):
        asked.append("Cookie" in request.headers)
        return answer if asked.count(True) > 1 and asked[-1] else real(request)

    web.pages["/notes/1"] = second_time
    _, first = first_check(web, "/", "/notes/1")
    assert not first.session_ended
    assert [page.path for page in first.private] == ["/"]


@pytest.mark.parametrize("answer", [REFUSED, (404, {}, ""), (302, {"Location": "/login"}, "")])
def test_an_app_that_ends_the_session_did_not_stop(web, answer):
    replayer, first = first_check(web, "/notes/1")
    web.pages, web.default = {}, answer
    look_again(replayer, first)
    check_still_there(replayer, first)
    assert first.session_ended
    assert replayer.limit.not_complete == []


def test_an_app_that_only_sends_visitors_to_its_login_can_stop_too(web):
    # This page is a redirect for everyone, so no other check uses it.
    web.pages["/home"] = 302, {"Location": "/notes"}, ""
    replayer, first = first_check(web, "/home")
    assert verdicts(first) == {"/home": Verdict.PROTECTED} and not first.protected
    check_still_there(replayer, first)
    assert replayer.limit.not_complete == []
    web.pages["/home"] = NOTHING[0]
    check_still_there(replayer, first)
    assert replayer.limit.not_complete == [APP_SILENT]


HTML = {"started": 1.0, "response_headers": [("Content-Type", "text/html")]}
BANNED = 403, {}, "too many wrong passwords"


BLOCKED = "<h1>Blocked</h1><p>Ask the owner of this app.</p>"
TO_LOGIN = 302, {"Location": "/login?next=/"}, ""
WAYS = [
    BANNED,
    (401, {}, BLOCKED),
    (404, {}, BLOCKED),
    (302, {"Location": "/blocked"}, ""),
    BLOCKED,
    lambda request: f"{BLOCKED} You asked for {request.path}, number {time.monotonic_ns()}",
]


def visited(web, *paths):
    """Do the first check on an app where a visitor opened these pages before the login."""
    replayer = Replayer(web.url, SECRET, pause=0)
    recorded = {BEFORE: [get(path, **HTML) for path in paths], ALICE: [get("/", COOKIE)]}
    first = check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
    check_not_banned(replayer, first)
    assert replayer.limit.not_complete == []
    return replayer, first


@pytest.mark.parametrize("way", WAYS)
def test_an_app_that_refuses_everyone_from_some_moment_is_noticed(web, way):
    # Many apps do this to an address that asks for too much, or tries too many passwords.
    web.pages |= {"/login": "<h1>Log in</h1>", "/join": "<h1>Sign up</h1>"}
    replayer, first = visited(web, "/login", "/join")
    web.pages["/join"] = way  # only this page is closed now
    check_not_banned(replayer, first)
    assert replayer.limit.not_complete == []
    web.pages, web.default = {"/blocked": BLOCKED}, way
    check_not_banned(replayer, first)
    assert replayer.limit.not_complete == [APP_REFUSES]


@pytest.mark.parametrize("way", WAYS[:4])
def test_an_app_with_one_page_for_visitors_can_refuse_them_too(web, way):
    # `/` was the form for the first account, and now it leads to the login.
    for paths in (["/login"], ["/"]):
        web.pages = {"/login": "<h1>Log in</h1>", "/": TO_LOGIN, "/blocked": BLOCKED}
        web.default = 404, {}, ""
        replayer, first = visited(web, *paths)
        web.pages, web.default = {"/blocked": BLOCKED}, way
        check_not_banned(replayer, first)
        assert replayer.limit.not_complete == [APP_REFUSES]


def test_an_app_that_already_refuses_during_the_first_look_is_noticed(web):
    # Then the second page looks like one that always leads somewhere else.
    def last_time(request):
        web.default = 302, {"Location": "/blocked"}, ""
        web.pages = {"/login": lambda _: left.pop() if left else web.default}
        return "<h1>Log in</h1>"

    left = ["<h1>Log in</h1>"]  # each page is asked twice
    web.pages |= {"/login": last_time, "/join": "<h1>Sign up</h1>"}
    replayer = Replayer(web.url, SECRET, pause=0)
    recorded = {BEFORE: [get(p, **HTML) for p in ("/login", "/join")], ALICE: []}
    first = check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
    check_not_banned(replayer, first)
    assert replayer.limit.not_complete == [APP_REFUSES]


CHANGES = {
    "the sign-up page is gone": {"/join": (404, {}, "")},
    "the sign-up page leads to the login": {"/join": TO_LOGIN},
    "the sign-up page is the login page now": {"/join": "<h1>Log in</h1>"},
    "the login page asks for more after wrong passwords": {"/login": "<h1>Log in</h1> 3 + 4 = ?"},
    "the login page leads to another one": {"/login": (302, {"Location": "/sso"}, "")},
}


@pytest.mark.parametrize("changes", CHANGES.values(), ids=CHANGES.keys())
def test_a_page_that_closes_is_not_an_app_that_refuses_everyone(web, changes):
    web.pages |= {"/login": "<h1>Log in</h1>", "/join": "<h1>Sign up</h1>"}
    replayer, first = visited(web, "/login", "/join")
    web.pages |= changes
    check_not_banned(replayer, first)
    assert replayer.limit.not_complete == []


def test_a_start_page_that_leads_to_the_login_is_not_an_app_that_refuses_everyone(web):
    # It was the form for the first account, and nothing else was open.
    count = iter(range(99))
    web.pages["/"] = lambda _: (302, {"Location": f"/login?state={next(count)}"}, "")
    replayer, first = visited(web, "/")
    assert first.for_visitors
    check_not_banned(replayer, first)
    assert replayer.limit.not_complete == []


def test_an_app_with_one_page_for_every_address_does_not_refuse_everyone(web):
    # The browser makes all pages itself, and the settings in this one can change.
    web.default = "<div id=app></div><script>signUp = true</script>"
    replayer, first = visited(web, "/login", "/join")
    web.default = "<div id=app></div><script>signUp = false</script>"
    check_not_banned(replayer, first)
    assert replayer.limit.not_complete == []


@pytest.mark.parametrize("answer", NOTHING)
@pytest.mark.parametrize("paths", [["/login"], ["/login", "/join"]])
def test_one_lost_answer_is_not_an_app_that_refuses_everyone(web, answer, paths):
    web.pages |= {"/login": "<h1>Log in</h1>", "/join": "<h1>Sign up</h1>"}
    replayer, first = visited(web, *paths)
    left = lost(answer)
    web.pages["/login"] = lambda _: left.pop() if left else "<h1>Log in</h1>"
    check_not_banned(replayer, first)
    assert not left
    assert replayer.limit.not_complete == []


def test_a_page_that_was_never_open_does_not_count(web):
    web.pages["/login"] = BANNED
    replayer = Replayer(web.url, SECRET, pause=0)
    recorded = {BEFORE: [get("/login", **HTML)], ALICE: [get("/", COOKIE)]}
    first = check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
    check_not_banned(replayer, first)
    assert replayer.limit.not_complete == []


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


@pytest.mark.parametrize("answer", [REFUSED, (404, {}, "not found"), (302, {"Location": "/"}, "")])
@pytest.mark.parametrize("place", [0, 1])
def test_two_made_up_names_with_other_answers_prove_nothing(web, answer, place):
    web.default = search(["nothing for unlatched-00000000"] * place + [answer])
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
    assert len(asked) == 7  # one that works, and then three addresses that are asked twice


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


# --- What we can't read -----------------------------------------------------

BODY = gzip.compress(CANARY.encode())
PACKED = ["br", "zstd", "x-gzip", "BR", "compress", "gzip, br", "gzip, gzip"]


@pytest.mark.parametrize("packed", PACKED)
def test_a_private_page_that_we_can_not_unpack_is_not_a_clean_result(web, packed):
    web.pages["/notes/1"] = page((200, {"Content-Encoding": packed}, BODY))
    replayer, first = first_check(web, "/", "/notes/1")
    assert verdicts(first)["/notes/1"] == Verdict.PROTECTED
    assert replayer.limit.not_complete == [UNREADABLE]


@pytest.mark.parametrize("packed", ["", "gzip", "GZIP", "identity", "utf-8", "gzip, identity"])
def test_a_private_page_that_we_can_read_is_fine(web, packed):
    # Some apps write their character set here by mistake. Then nothing is packed.
    body = BODY if "gzip" in packed.lower() else CANARY
    web.pages["/notes/1"] = page((200, {"Content-Encoding": packed}, body))
    replayer, first = first_check(web, "/", "/notes/1")
    assert [p.has_canary for p in first.protected] == [False, True]
    assert replayer.limit.not_complete == []


def test_a_page_that_is_not_packed_as_it_says_can_not_be_read(web):
    web.pages["/notes/1"] = page((200, {"Content-Encoding": "gzip"}, CANARY))
    assert first_check(web, "/notes/1")[0].limit.not_complete == [UNREADABLE]


def test_an_open_page_from_before_the_login_can_hide_our_text_too(web):
    before = [get("/open", started=1.0)]
    for kind, reasons in (("text/html", [UNREADABLE]), ("text/css", [])):
        web.pages["/open"] = 200, {"Content-Encoding": "br", "Content-Type": kind}, BODY
        replayer = Replayer(web.url, SECRET, pause=0)
        recorded = {BEFORE: before, ALICE: [get("/open", COOKIE)]}
        first = check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
        assert verdicts(first) == {"/open": Verdict.PUBLIC}
        assert replayer.limit.not_complete == reasons


def test_an_answer_that_only_others_get_packed_is_not_closed(web):
    packed = 200, {"Content-Encoding": "br"}, BODY
    web.pages["/notes/1"] = page(CANARY, packed)
    replayer, first = first_check(web, "/", "/notes/1")
    result = as_bob(replayer, first)
    assert (result.closed, result.unanswered) == ([], 1)
    assert replayer.limit.not_complete == [UNREADABLE]
    replayer.limit.not_complete.clear()
    web.pages["/notes/1"] = lambda r: packed if "Remote-User" in r.headers else REFUSED
    assert headers(replayer, first).not_tested
    assert replayer.limit.not_complete == [UNREADABLE]


def look_around(web):
    """Run checks 1, 2 and 6 on a file that someone opened."""
    web.pages.setdefault("/files/a.txt", page("mine"))
    replayer, first = first_check(web, "/files/a.txt")
    recorded = {BEFORE: [], ALICE: [get("/files/a.txt", COOKIE)]}
    listings = check_listings(replayer, recorded, canary=CANARY)
    return first, listings, check_well_known(replayer, recorded, {}), replayer.limit.not_complete


@pytest.mark.parametrize("path", ["/files/", "/.env", "/metrics"])
def test_an_open_address_that_we_can_not_unpack_was_not_tested(web, path):
    web.pages[path] = 200, {"Content-Encoding": "br"}, BODY
    _, listings, well_known, reasons = look_around(web)
    assert reasons == [UNREADABLE]
    assert not listings.results and not well_known.results
    assert path not in [*listings.closed, *well_known.closed]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_an_app_that_packs_its_refusals_is_a_complete_test(web, status):
    # We ask for no packing, but some apps always do it. This is still a no.
    refused = status, {"Content-Encoding": "br"}, BODY
    web.default = refused
    web.pages["/files/a.txt"] = page("mine", stranger=refused)
    web.pages["/.env"] = status, {"Content-Encoding": "br"}, b"another page"
    first, listings, well_known, reasons = look_around(web)
    assert verdicts(first) == {"/files/a.txt": Verdict.PROTECTED}
    assert (listings.closed, len(well_known.closed), well_known.asked) == (["/files/"], 13, 13)
    assert reasons == []


def test_a_packed_page_that_is_on_every_address_is_not_a_well_known_one(web):
    web.default = 200, {"Content-Encoding": "br"}, BODY
    recorded = {BEFORE: [], ALICE: [get("/notes/1", COOKIE)]}
    replayer = Replayer(web.url, SECRET, pause=0)
    assert len(check_well_known(replayer, recorded, {}).closed) == 13
    assert replayer.limit.not_complete == []


def test_a_packed_page_that_changes_does_not_prove_that_the_session_ended(web):
    count = iter(range(100, 999))
    packed = lambda text: (200, {"Content-Encoding": "br"}, gzip.compress(text.encode()))  # noqa: E731
    web.pages["/notes/1"] = lambda r: page(packed(f"{next(count)}" * next(count)))(r)
    replayer, first = first_check(web, "/notes/1")
    logout = check_after_logout(replayer, first, [LOGOUT])
    assert (logout.tested, logout.still_open) == (0, [])
    web.pages["/notes/1"] = page(packed("mine"))
    replayer, first = first_check(web, "/notes/1")
    # The same bytes are the same page, also if we can't read them.
    assert check_after_logout(replayer, first, [LOGOUT]).still_open == ["/notes/1"]
    web.pages["/notes/1"] = REFUSED
    assert check_after_logout(replayer, first, [LOGOUT]).tested == 1


# --- A whole run ------------------------------------------------------------


@pytest.fixture
def tight_run(web, whole_run, monkeypatch):  # noqa: F811
    """A run on an app without mistakes. `stops` says before which command it stops, and how."""

    def start(sign_up, stops=None, answer=None):
        ended = []

        def private(request):
            cookie = request.headers.get("Cookie", "")
            if "session=other" in cookie:
                return "welcome guest"
            return CANARY if "session=s1" in cookie and not ended else REFUSED

        def do(self, command, asked=FakeBrowser.do, **values):
            if command == stops:
                web.pages, web.default = {}, answer
            if command == "leave":
                ended.append(True)
            done = asked(self, command, **values)
            if command == "second" and not sign_up:
                done |= {"sign_up": "", "no_sign_up": REFUSED_SIGN_UP}
            return done

        web.pages = {"/note": private, "/me": private, "/": "<h1>Log in</h1>"}
        opened = whole_run.recording.split()[ALICE]
        whole_run.recording.split = lambda: {BEFORE: [get("/", **HTML)], ALICE: opened}
        # As in a real run: after the logout, the recording has nothing of the second account.
        current = whole_run.recording.current
        whole_run.recording.current = lambda: current()[-1:] if ended else current()
        monkeypatch.setattr(FakeBrowser, "do", do)
        return whole_run()[0]

    return start


@pytest.mark.parametrize("answer", NOTHING)
@pytest.mark.parametrize("stops", ["second", "leave", "stranger"])
@pytest.mark.parametrize("sign_up", [True, False])
def test_an_app_that_stops_halfway_is_never_a_clean_result(tight_run, answer, stops, sign_up):
    report = tight_run(sign_up, stops, answer)
    assert report.not_complete == [APP_SILENT] and report.incomplete
    assert [f.check for f in report.findings] == [Check.SIGN_UP] * sign_up
    # It did not refuse a login or a new account, because it did not even look at it.
    assert not report.closed & {Check.LOGIN, Check.LOGIN_HEADER, Check.LOCAL_HEADER}
    assert (Check.LOGOUT in report.closed) == (stops == "stranger")
    assert (Check.SIGN_UP in report.closed) == (not sign_up and stops != "second")


@pytest.mark.parametrize("sign_up", [True, False])
def test_an_app_that_keeps_working_is_a_complete_test(tight_run, sign_up):
    report = tight_run(sign_up)
    assert report.not_complete == []
    assert [f.check for f in report.findings] == [Check.SIGN_UP] * sign_up
    closed = {Check.LOGIN, Check.LOGOUT, Check.LOGIN_HEADER, Check.LOCAL_HEADER}
    assert closed <= report.closed


@pytest.mark.parametrize("answer", NOTHING)
def test_an_old_session_stays_a_finding_if_strangers_get_no_answer(web, answer):
    replayer, first = first_check(web, "/notes/1")
    web.pages["/notes/1"] = page(f"note {CANARY}", stranger=answer)
    assert check_after_logout(replayer, first, [LOGOUT]).still_open == ["/notes/1"]


@pytest.mark.parametrize("answer", NOTHING)
@pytest.mark.parametrize("for_good", [True, False])
def test_an_app_that_stops_between_the_headers_is_noticed(
    web, tight_run, monkeypatch, answer, for_good
):
    def stops(*args, real=run.check_login_headers, **options):
        me = web.pages["/me"]

        def last_page(request):
            if "X-Forwarded-For" not in request.headers:
                return me(request)
            if for_good:
                web.pages, web.default = {}, answer
            return answer

        web.pages["/me"] = last_page
        result = real(*args, **options)
        assert (result.tried, result.unanswered) == (1, 1)
        return result

    monkeypatch.setattr(run, "check_login_headers", stops)
    report = tight_run(False)
    assert report.not_complete == [APP_SILENT] * for_good
    assert (report.login_by_header == "not accepted") != for_good
    assert Check.LOCAL_HEADER not in report.closed  # one page was never tested


# --- A login that ends by itself --------------------------------------------


@pytest.mark.parametrize(
    ("login_page", "why"),
    [
        (REFUSED, "the login already stopped working before the logout"),
        # This can also be a page that everyone may see.
        ((200, {}, "<h1>Log in</h1>"), "without a login, the pages look the same now"),
    ],
)
def test_a_login_that_already_ended_says_nothing_about_the_logout(web, login_page, why):
    # Some tokens only work for a few minutes, and only the page itself can get a new one.
    web.pages |= {path: page(f"mine {path}", stranger=login_page) for path in ("/a", "/c", "/b")}
    web.default = login_page
    replayer, first = first_check(web, "/a", "/c", "/b")
    web.pages["/a"] = web.pages["/c"] = login_page
    look_again(replayer, first)
    logout = check_after_logout(replayer, first, [LOGOUT])
    assert (logout.tested, logout.still_open, logout.not_tested) == (1, ["/b"], None)
    web.pages["/b"] = login_page
    look_again(replayer, first)
    logout = check_after_logout(replayer, first, [LOGOUT])
    assert (logout.tested, logout.still_open, logout.not_tested) == (0, [], why)


def test_a_login_that_works_until_the_logout_is_tested(web):
    replayer, first = first_check(web, "/", "/notes/1")
    look_again(replayer, first)
    web.pages = dict.fromkeys(web.pages, REFUSED)
    logout = check_after_logout(replayer, first, [LOGOUT])
    assert (logout.tested, logout.still_open, logout.not_tested) == (2, [], None)


@pytest.mark.parametrize("ban", [BANNED, (401, {}, ""), (302, {"Location": "/blocked"}, "")])
@pytest.mark.parametrize("stops", ["second", "leave", "stranger"])
def test_an_app_that_bans_us_is_never_a_clean_result(tight_run, stops, ban):
    report = tight_run(True, stops, ban)
    assert report.not_complete == [APP_REFUSES] and report.incomplete
    assert [f.check for f in report.findings] == [Check.SIGN_UP]
    assert report.login_by_header.startswith("not tested")
    assert not report.closed & {Check.LOGIN, Check.LOGIN_HEADER, Check.LOCAL_HEADER}


@pytest.mark.parametrize("for_good", [True, False])
def test_an_app_that_refuses_everyone_during_the_first_checks_is_noticed(
    web, tight_run, monkeypatch, for_good
):
    # The well-known addresses are what attackers ask for, so they can be the reason. And many apps
    # forget it after a minute, so we have to look before the browser goes on.
    def ask(*args, real=run.check_well_known):
        result = real(*args)
        was, web.pages = web.pages, {}
        web.default = 302, {"Location": "/blocked"}, ""

        def pause(*args, now=run.check_not_banned):
            now(*args)
            if not for_good:
                web.pages, web.default = was, (404, {}, "")

        monkeypatch.setattr(run, "check_not_banned", pause)
        return result

    monkeypatch.setattr(run, "check_well_known", ask)
    report = tight_run(False)
    assert report.not_complete == [APP_REFUSES] and report.incomplete
    assert not report.findings and not report.closed
    # It did not refuse a new account or a login: it did not even look at them.
    for answer in (report.sign_up, report.logins, report.login_by_header):
        assert answer == f"not tested: {APP_REFUSES}"


# --- A password that can be an address --------------------------------------


def test_a_run_only_keeps_a_password_in_the_report_if_it_is_an_address(whole_run, monkeypatch):  # noqa: F811
    logins = [("a", "/S3cret99"), ("b", "/public/note"), ("c", "/magic-login"), ("d", "/metrics")]
    secret = []

    def with_logins(_, addresses, real=run.private_passwords):
        secret.append(real(logins, addresses))
        return secret[-1]

    monkeypatch.setattr(run, "private_passwords", with_logins)
    pages = whole_run.recording.split() | {
        BEFORE: [get("/public/note/1")],
        Phase(SIGNING_IN, None, 1.5): [get("/magic-login")],
    }
    whole_run.recording.split = lambda: pages
    whole_run()
    # The one from the login itself is a way in, so that one is a secret.
    assert secret == [{"/S3cret99", "/magic-login"}]
