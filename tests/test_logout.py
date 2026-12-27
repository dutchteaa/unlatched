"""Check 3: does an old session still work after logging out?"""

import base64
import json

import pytest
from test_replay import CANARY, COOKIE, FRAME, SECRET, App, check, get, needs, private

from unlatched.record import AFTER_LOGOUT, Exchange, Phase
from unlatched.replay import (
    COPY_THIS,
    NOT_THE_LOGIN,
    Replayer,
    Session,
    check_after_logout,
    token_expiry,
)

AFTER = Phase(AFTER_LOGOUT, None, 20.0)


@pytest.fixture
def web():
    app = App()
    app.pages = {"/a": private("mine"), "/b": private("also mine"), "/about": "about"}
    yield app
    app.server.shutdown()
    app.server.server_close()


def logout(path="/logout", **fields):
    return Exchange(started=21, method="POST", path=path, status=302, **fields)


def run(web, after, change=lambda: None):
    first = check(web, [get(p, COOKIE) for p in ("/a", "/b", "/about")])
    change()
    return check_after_logout(Replayer(web.url, SECRET, pause=0), first, after)


def test_a_session_that_survives_logout_is_one_finding(web):
    result = run(web, [logout()])
    assert result.still_open == ["/a", "/b"]
    assert result.not_tested is None


def with_headers(text, *names):
    """A page that needs the session, and also these headers."""

    def answer(request):
        return private(text)(request) if all(map(request.headers.get, names)) else (401, {}, "no")

    return answer


def test_we_know_which_other_headers_the_old_session_needs(web):
    # Otherwise someone who tries our command gets an error, and thinks that we were wrong.
    web.pages = {"/a": with_headers("mine", "X-Csrf-Token", "X-Requested-With")}
    sent = [COOKIE, ("X-Csrf-Token", "c5"), ("X-Requested-With", "fetch"), ("X-Trace", "t7")]
    first = check(web, [get("/a", *sent)])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == ["/a"]
    # The value of the first one can be a secret. Everyone may know the other one.
    assert result.needs == (("X-Csrf-Token", COPY_THIS), ("X-Requested-With", "fetch"))


def test_an_error_that_repeats_the_address_does_not_open_the_old_page(web):
    path = f"/files/{CANARY}.txt"
    web.default = lambda request: (404, {}, f"Cannot GET {request.path}")
    page = with_headers(f"note {CANARY}", "X-Csrf-Token")
    web.pages = {path: lambda r: page(r) if r.headers.get("X-Csrf-Token") else web.default(r)}
    first = check(web, [get(path, COOKIE, ("X-Csrf-Token", "c5"))])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == [path]
    assert result.needs == (("X-Csrf-Token", COPY_THIS),)


def test_a_token_can_need_the_cookie_too(web):
    def both(request):
        token = request.headers.get("Authorization") == "Bearer t1"
        return private("mine")(request) if token else (401, {}, "no")

    web.pages = {"/a": both}
    first = check(web, [get("/a", COOKIE, ("Authorization", "Bearer t1"))])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert (result.credential, result.needs) == ("Authorization", (("Cookie", COPY_THIS),))


@pytest.mark.parametrize(
    ("sent", "more"),
    [
        ([COOKIE], True),
        ([("Cookie", "session=s1")], False),
        # Then the command has a token, and says it if the page needs a cookie too.
        ([COOKIE, ("Authorization", "Bearer t1")], False),
    ],
)
def test_we_know_if_someone_can_copy_the_wrong_cookie(web, sent, more):
    first = check(web, [get("/a", *sent)])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == ["/a"]
    assert result.more_cookies == more


def test_a_session_that_only_needs_itself_has_no_other_headers(web):
    first = check(web, [get("/a", COOKIE, ("X-Csrf-Token", "c5"), ("X-Trace", "t7"))])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == ["/a"]
    assert result.needs == ()


def test_looking_for_the_headers_does_not_close_the_other_pages(web):
    # The app ends the session after a request without the header.
    ended = []

    def page(request):
        if not request.headers.get("X-Csrf-Token") and request.headers.get("Cookie"):
            ended.append(True)
        return (401, {}, "no") if ended else private("mine")(request)

    web.pages = {"/a": page, "/b": page}
    first = check(web, [get(p, COOKIE, ("X-Csrf-Token", "c5")) for p in web.pages])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == ["/a", "/b"]
    # We could not find out which ones, so name all that we sent.
    assert result.needs == (("X-Csrf-Token", COPY_THIS),)


def test_the_command_is_for_an_address_that_we_did_not_change(web):
    web.pages = {"/a?token=abc": private("mine"), "/b": private("also mine")}
    first = check(web, [get(p, COOKIE) for p in web.pages])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    # The command opens the first one.
    assert result.still_open == ["/b", "/a"]


def test_a_session_that_ends_is_fine(web):
    result = run(web, [logout()], lambda: web.pages.update({"/a": "log in", "/b": (401, {}, "")}))
    assert result.still_open == []
    assert result.tested == 2


def test_pages_that_change_every_time_are_still_recognised(web):
    count = iter(range(10, 99))
    web.pages["/a"] = lambda r: private(f"mine at 12:00:{next(count)}")(r)
    assert "/a" in run(web, [logout()]).still_open


@pytest.mark.parametrize("stranger", [(302, {"Location": "/login"}, ""), "<p>Log in</p>"])
def test_a_page_that_changed_can_still_be_open(web, stranger):
    # Such as a page with the time on it, or a list that says that you logged out.
    def notes(text):
        return lambda r: text if "session=s1" in r.headers.get("Cookie", "") else stranger

    web.default = stranger
    web.pages["/a"] = notes(f"<li>{CANARY}</li>")
    web.pages["/b"] = notes("<p>logged in at 12:00</p>")

    def change():
        web.pages["/a"] = notes(f"<li>{CANARY}</li><li>logged out</li>")
        web.pages["/b"] = notes("<p>logged in at 12:01</p><p>logged out</p>")

    result = run(web, [logout()], change)
    assert result.still_open == ["/a"]
    # Our text is not on the other one, so we can't tell. That is not the same as closed.
    assert (result.tested, result.unanswered) == (1, 1)


def test_our_text_in_a_cookie_does_not_prove_that_the_session_still_works(web):
    # The app keeps the last search in the browser, and shows it on its login page.
    ended = []

    def page(request):
        cookies = request.headers.get("Cookie", "")
        if "session=s1" in cookies and not ended:
            return "mine"
        return f"<p>Log in</p><p>You looked for {CANARY}</p>" if "last=" in cookies else "Log in"

    web.pages, web.default = {}, page
    first = check(web, [get("/a", ("Cookie", f"session=s1; last={CANARY}"))])
    ended.append(True)
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert first.private and result.still_open == []


def test_pages_that_all_changed_do_not_prove_that_the_session_ended(web):
    change = lambda: web.pages.update({"/a": private("other"), "/b": private("news")})  # noqa: E731
    result = run(web, [logout()], change)
    assert (result.tested, result.still_open) == (0, [])
    assert "look different" in result.not_tested


def test_our_text_does_not_count_if_it_is_in_the_address_or_open_to_all(web):
    path = f"/search?q={CANARY}"
    web.pages[path] = private(f"found {CANARY}")
    web.pages["/a"] = private(f"mine {CANARY}")
    first = check(web, [get(path, COOKIE), get("/a", COOKIE)])
    web.pages[path] = f"log in to search {CANARY}"
    web.pages["/a"] = f"for everyone {CANARY}"
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == []


def only_with(parameter, text="mine"):
    refused = (403, {}, "wrong link")
    return {f"/blob/1?{parameter}": text, "/blob/1": refused, "/blob/1?v=1": refused}


@pytest.mark.parametrize("name", ["signature", "sig", "X-Signature"])
def test_a_signed_link_says_nothing_about_the_session(web, name):
    # It works for everyone who has it, so also after the logout.
    web.pages |= only_with(f"v=1&{name}=0123456789abcdef")
    first = check(web, [get(f"/blob/1?v=1&{name}=0123456789abcdef", COOKIE), get("/a", COOKIE)])
    assert [page.path for page in first.private] == ["/blob/1?v=1", "/a"]
    web.pages["/a"] = 401, {}, ""
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert (result.still_open, result.tested) == ([], 1)


def test_an_address_without_a_signature_is_not_asked_more_often(web):
    first = check(web, [get("/a", COOKIE)])
    web.seen.clear()
    check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert ["cookie" in headers for headers in web.headers_for("/a")] == [True, False, False]


@pytest.mark.parametrize(
    ("parameter", "cookie"),
    [
        ("token=0123456789abcdef", "s1"),  # this can be the session itself
        ("signature=0123456789abcdef", "0123456789abcdef"),
        ("signature=0123456789abcdef&token=x", "s1"),
    ],
)
def test_a_session_in_an_address_is_not_a_signed_link(web, parameter, cookie):
    web.pages |= only_with(parameter)
    first = check(web, [get(f"/blob/1?{parameter}", ("Cookie", f"session={cookie}"))])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == ["/blob/1"]


def test_a_part_of_a_page_that_everyone_gets_says_nothing_about_the_session(web):
    # Without a login we leave out the header, so the difference is not the login.
    web.pages["/a"] = needs("Next-Url", FRAME)
    first = check(web, [get("/b", COOKIE), get("/a", COOKIE, ("Next-Url", "/b"))])
    web.pages["/b"] = 401, {}, ""
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert (result.still_open, result.tested) == ([], 1)


@pytest.mark.parametrize(
    ("page", "found"),
    [
        ("0: a frame without data", False),  # maybe this header is a login, but we can't tell
        (f"0: my notes {CANARY}", True),  # everyone may have a frame, but not our notes
    ],
)
def test_a_header_that_we_do_not_know_only_counts_if_our_text_is_there(web, page, found):
    web.pages["/a"] = needs("X-Tree", page, (401, {}, ""))
    first = check(web, [get("/a", COOKIE, ("X-Tree", "[b,[a]]"))])
    assert [p.path for p in first.private] == ["/a"]
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == ["/a"] * found
    assert found or result.not_tested == NOT_THE_LOGIN


@pytest.mark.parametrize("name", ["X-Auth-Token", "X-Session-Id", "Api-Key", "X-Vault-Token"])
def test_a_session_in_an_unusual_header_is_still_found(web, name):
    web.pages["/a"] = needs(name, "mine", (401, {}, ""))
    first = check(web, [get("/a", (name, "0123456789abcdef"), ("X-Tree", "[b]"))])
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == ["/a"]


def test_a_session_in_a_cookie_is_found_on_a_page_that_needs_a_header_too(web):
    web.pages["/a"] = needs("X-Tree", needs("Cookie", "mine"))
    web.pages["/c"] = needs("Next-Url", needs("Cookie", "mine too"))
    headers = COOKIE, ("Next-Url", "/b")
    pages = [get("/b", COOKIE), get("/a", COOKIE, ("X-Tree", "[b]")), get("/c", *headers)]
    first = check(web, pages)
    result = check_after_logout(Replayer(web.url, SECRET, pause=0), first, [logout()])
    assert result.still_open == ["/b", "/a", "/c"]


def test_a_login_page_with_the_time_on_it_is_closed(web):
    count = iter(range(100, 999))
    change = lambda: web.pages.update(  # noqa: E731
        {path: lambda r: f"<p>Log in</p> at {next(count)}" for path in ("/a", "/b")}
    )
    result = run(web, [logout()], change)
    assert (result.tested, result.still_open) == (2, [])


def test_a_page_that_is_the_same_for_everyone_is_not_private(web):
    # A single-page app sends this page for every address, with or without a login.
    web.default = (200, {}, "<script src=app.js></script>")
    first = check(web, [get("/dashboard", COOKIE), get("/a", COOKIE)])
    assert [page.path for page in first.private] == ["/a"]


def test_no_logout_means_not_tested(web):
    assert "no logout" in run(web, [get("/about")]).not_tested
    assert "no logout" in run(web, []).not_tested


def test_nothing_protected_means_not_tested(web):
    web.pages = {"/a": "open", "/b": "open"}
    assert "protected" in run(web, [logout()]).not_tested


@pytest.mark.parametrize(
    "request_",
    [
        logout("/api/auth/signout"),
        Exchange(started=21, method="DELETE", path="/api/session", status=204),
        logout("/exit", response_headers=[("Set-Cookie", "session=; Max-Age=0; Path=/")]),
        logout(
            "/exit",
            response_headers=[("Set-Cookie", "session=x; Expires=Thu, 01 Jan 1970 00:00:00 GMT")],
        ),
    ],
)
def test_a_logout_is_recognised_in_several_ways(web, request_):
    assert run(web, [request_]).not_tested is None


def test_the_last_cookies_before_logout_are_used(web):
    def page(request):
        ok = "session=s9" in request.headers.get("Cookie", "") or not web.rotated
        return "mine" if ok and "session" in request.headers.get("Cookie", "") else (401, {}, "")

    web.rotated = False
    web.pages["/a"] = page

    def rotate():
        web.rotated = True

    last = logout(request_headers=[("Cookie", "session=s9")])
    assert "/a" in run(web, [last], rotate).still_open


def jwt(payload):
    part = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"eyJhbGciOiJIUzI1NiJ9.{part}.c2lnbmF0dXJl"


def test_the_expiry_of_a_token_is_found():
    session = Session([get("/", ("Authorization", f"Bearer {jwt({'exp': 1800000000})}"))])
    assert token_expiry(session) == 1800000000
    session = Session([get("/", ("Cookie", f"auth={jwt({'exp': 1800000001})}"))])
    assert token_expiry(session) == 1800000001


@pytest.mark.parametrize("value", ["abc", "eyJ.eyJ.x", jwt({}), jwt({"exp": "soon"}), jwt([1])])
def test_other_values_have_no_expiry(value):
    assert token_expiry(Session([get("/", ("Cookie", f"auth={value}"))])) is None
