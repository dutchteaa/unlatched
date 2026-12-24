"""Check 3: does an old session still work after logging out?"""

import base64
import json

import pytest
from test_replay import COOKIE, SECRET, App, check, get, private

from unlatched.record import AFTER_LOGOUT, Exchange, Phase
from unlatched.replay import Replayer, Session, check_after_logout, token_expiry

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


def test_a_session_that_ends_is_fine(web):
    result = run(web, [logout()], lambda: web.pages.update({"/a": "log in", "/b": (401, {}, "")}))
    assert result.still_open == []
    assert result.tested == 2


def test_pages_that_change_every_time_are_still_recognised(web):
    count = iter(range(10, 99))
    web.pages["/a"] = lambda r: private(f"mine at 12:00:{next(count)}")(r)
    assert "/a" in run(web, [logout()]).still_open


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
