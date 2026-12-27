"""Check 7: does the app believe a request that just says who is asking?"""

import pytest
from test_replay import CANARY, COOKIE, SECRET, App, check, get

from unlatched.login_headers import HEADERS, Kind
from unlatched.replay import Replayer, check_login_headers

NOTE = f"note {CANARY}"
REFUSED = 401, {}, "log in first"
OWNER = ["owner", "owner@example.com"]


@pytest.fixture
def web():
    app = App()
    yield app
    app.server.shutdown()
    app.server.server_close()


def private(text, believes=lambda headers: False):
    """A page for whoever has the session, or for a request with headers that the app believes."""

    def page(request):
        known = "session=s1" in request.headers.get("Cookie", "")
        return text if known or believes(request.headers) else REFUSED

    return page


def sent(name, *values):
    """Believe this header, if it has one of these values."""
    return lambda headers: headers.get(name) in values


def run(web, *paths, names=OWNER, before=(), change=lambda: None, **options):
    first = check(web, [get(path, COOKIE) for path in paths], before)
    change()
    web.seen.clear()
    replayer = Replayer(web.url, SECRET, pause=0, **options)
    return check_login_headers(replayer, first, names, canary=CANARY)


def names_in(trusted):
    return [name for name, _ in trusted.headers]


# --- What it finds ----------------------------------------------------------


@pytest.mark.parametrize("header", [name for name, kind in HEADERS.items() if kind != Kind.PLACE])
def test_every_header_that_names_a_user_is_found_by_itself(web, header):
    value = "owner@example.com" if HEADERS[header] == Kind.EMAIL else "owner"
    web.pages["/notes/1"] = private(NOTE, sent(header, value))
    result = run(web, "/notes/1")
    assert result.user.headers == [(header, value)]
    assert result.user.paths == ["/notes/1"]
    assert result.place is None
    assert result.not_tested is None


@pytest.mark.parametrize("header", [name for name, kind in HEADERS.items() if kind == Kind.PLACE])
def test_every_header_about_the_place_is_found_by_itself(web, header):
    web.pages["/notes/1"] = private(NOTE, sent(header, "127.0.0.1"))
    result = run(web, "/notes/1")
    assert result.place.headers == [(header, "127.0.0.1")]
    assert result.user is None


def test_a_file_that_opens_under_every_name_is_found(web):
    file = private(f"my notes {CANARY}", sent("Remote-User", "owner"))
    web.default = lambda request: file(request) if "/12/" in request.path else (404, {}, "gone")
    path = f"/files/12/{CANARY}.txt"
    assert run(web, path).user.paths == [path]


def test_an_app_that_wants_an_email_address_as_the_name(web):
    web.pages["/notes/1"] = private(NOTE, sent("Remote-User", "owner@example.com"))
    assert run(web, "/notes/1").user.headers == [("Remote-User", "owner@example.com")]


def test_admin_is_tried_too_also_if_we_know_no_name(web):
    web.pages["/notes/1"] = private(NOTE, sent("X-WebAuth-User", "admin"))
    assert run(web, "/notes/1").user.headers == [("X-WebAuth-User", "admin")]
    result = run(web, "/notes/1", names=[])
    assert result.user.headers == [("X-WebAuth-User", "admin")]


def test_headers_that_only_work_together_are_all_named(web):
    both = lambda h: h.get("Remote-User") == "owner" and "X-Forwarded-Email" in h  # noqa: E731
    web.pages["/notes/1"] = private(NOTE, both)
    trusted = run(web, "/notes/1").user
    assert names_in(trusted) == [n for n, kind in HEADERS.items() if kind != Kind.PLACE]


def test_an_app_that_refuses_a_place_it_does_not_trust(web):
    # So these headers must never be in one request with the others.
    believes = lambda h: h.get("Remote-User") == "owner" and "X-Real-IP" not in h  # noqa: E731
    web.pages["/notes/1"] = private(NOTE, believes)
    assert names_in(run(web, "/notes/1").user) == ["Remote-User"]


def test_every_page_that_opens_is_listed_but_at_most_five_are_tried(web):
    paths = [f"/notes/{number}" for number in range(8)]
    for path in paths:
        web.pages[path] = private(NOTE, sent("Remote-User", "owner"))
    result = run(web, *paths)
    assert result.user.paths == paths[:5]
    assert result.tried == 5
    assert {path for path, _ in web.seen} == set(paths[:5])


# --- What is nothing --------------------------------------------------------


def test_an_app_that_ignores_the_headers_is_fine(web):
    web.pages["/notes/1"] = private(NOTE)
    result = run(web, "/notes/1")
    assert (result.user, result.place, result.not_tested) == (None, None, None)
    assert result.tried == 1


def test_a_page_without_our_text_is_nothing(web):
    # It is different, but only our text proves that this is a private page of our account.
    def note(request):
        if "session=s1" in request.headers.get("Cookie", ""):
            return NOTE
        name = request.headers.get("Remote-User")
        return f"Hello {name}, please log in" if name else REFUSED

    web.pages["/notes/1"] = note
    result = run(web, "/notes/1")
    assert (result.user, result.not_tested) == (None, None)


def test_a_page_that_only_repeats_the_address_is_nothing(web):
    path = f"/search?q={CANARY}"

    def search(request):
        if "session=s1" in request.headers.get("Cookie", ""):
            return f"1 result: {CANARY}"
        if "Remote-User" in request.headers:
            return f"nothing for {request.path.partition('=')[2]}"
        return REFUSED

    web.default = search
    assert run(web, path).user is None


def test_an_error_page_with_the_name_from_the_address_is_nothing(web):
    path = f"/me/{CANARY}/settings"

    def settings(request):
        if "Remote-User" in request.headers:
            return 404, {}, f"<h1>me / {CANARY}</h1> not found"
        return private(NOTE)(request)

    web.pages[path] = settings
    result = run(web, path)
    assert (result.user, result.place, result.tried) == (None, None, 1)


def test_a_redirect_that_only_repeats_the_address_is_a_closed_page(web):
    path = f"/notes/{CANARY}"  # with another name, the answer is 404
    page = private(NOTE, sent("Remote-User", "owner"))
    to_login = 302, {"Location": f"/login?next={path}"}, ""
    web.pages[path] = lambda r: to_login if page(r) == REFUSED else NOTE
    web.pages["/login"] = "log in"
    result = run(web, path, before=[get("/login", started=1.0)])
    assert result.user.headers == [("Remote-User", "owner")]
    assert result.tried == 1


def test_a_file_that_is_named_after_our_text_still_counts(web):
    path = f"/files/{CANARY}.txt"
    web.pages[path] = private(CANARY, sent("Remote-User", "owner"))
    assert run(web, path).user.paths == [path]


def test_a_page_that_is_open_by_now_proves_nothing(web):
    web.pages["/notes/1"] = private(NOTE)
    result = run(web, "/notes/1", change=lambda: web.pages.update({"/notes/1": NOTE}))
    assert (result.user, result.place) == (None, None)
    assert result.not_tested


def test_only_private_pages_with_our_text_are_used(web):
    web.pages |= {"/me": private("just me"), "/open": NOTE}
    result = run(web, "/me", "/open")
    assert result.not_tested == "no private page had our test text in it"
    assert web.seen == []


@pytest.mark.parametrize("answer", [(502, {"Server": "mitmproxy 1"}, ""), (429, {}, "slow down")])
def test_an_app_that_stopped_answering_was_not_tested(web, answer):
    web.pages["/notes/1"] = private(NOTE)
    result = run(web, "/notes/1", change=lambda: web.pages.update({"/notes/1": answer}))
    assert result.not_tested
    assert result.tried == 0


def test_a_page_that_only_stops_answering_with_these_headers_was_not_tested(web):
    page = private(NOTE)
    no_answer = 502, {"Server": "mitmproxy 1"}, ""
    web.pages["/notes/1"] = lambda r: no_answer if "X-Real-IP" in r.headers else page(r)
    assert run(web, "/notes/1").not_tested


# --- What we send -----------------------------------------------------------


def test_nothing_of_a_session_is_ever_sent(web):
    web.pages["/notes/1"] = private(NOTE, sent("Remote-User", "owner"))
    page = get("/notes/1", COOKIE, ("Authorization", "Bearer x"), ("X-Key", "k"), ("Accept", "a"))
    first = check(web, [page])
    web.seen.clear()
    check_login_headers(Replayer(web.url, SECRET, pause=0), first, OWNER, canary=CANARY)
    assert web.seen
    for _, headers in web.seen:
        assert not {"cookie", "authorization", "x-key"} & set(headers)
        assert headers["accept"] == "a"


def test_headers_for_an_email_address_only_get_one(web):
    web.pages["/notes/1"] = private(NOTE)
    run(web, "/notes/1")
    values = {headers.get("x-forwarded-email") for _, headers in web.seen}
    assert values == {None, "owner@example.com"}
    # Without an address there is nothing to fill in.
    run(web, "/notes/1", names=["owner"])
    assert not any("x-forwarded-email" in headers for _, headers in web.seen)


@pytest.mark.parametrize("name", ["jos\u00e9", "a\r\nX-Other: b", " ", "\x1b[31m"])
def test_a_name_that_does_not_fit_in_a_header_is_left_out(web, name):
    web.pages["/notes/1"] = private(NOTE)
    result = run(web, "/notes/1", names=[name])
    assert result.not_tested is None
    assert {headers.get("remote-user") for _, headers in web.seen} == {None, "admin"}
    # So this is the same as knowing no name at all.
    assert result.only_admin
    assert not run(web, "/notes/1").only_admin
