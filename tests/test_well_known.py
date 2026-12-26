"""Check 6: a few addresses that scanners try first on every new server."""

import time

import pytest
from test_replay import ALICE, BEFORE, COOKIE, SECRET, App, get

from unlatched.classify import Verdict
from unlatched.replay import Replayer, check_well_known
from unlatched.well_known import ADDRESSES

ENV = "# settings\nDB_PASSWORD=hunter2\nexport SECRET_KEY='abc=def'\nEMPTY=\n"
# What the real thing looks like.
EXAMPLES = {
    "/.git/config": "[core]\n\trepositoryformatversion = 0\n",
    "/.git/HEAD": "ref: refs/heads/main\n",
    "/.env": ENV,
    "/metrics": "# HELP http_requests_total All requests.\nhttp_requests_total 12\n",
    "/debug/vars": '{"cmdline": ["/app"], "memstats": {"Alloc": 1}}',
    "/server-status": "<html><h1>Server Status</h1><dl><dt>Server uptime:  2 hours</dt></dl>",
    "/actuator": '{"_links": {"self": {"href": "http://a/actuator"}}}',
    "/actuator/env": '{"activeProfiles": [], "propertySources": []}',
    "/debug/pprof/": "<html><a href='goroutine?debug=2'>full goroutine stack dump</a></html>",
    "/phpinfo.php": "<html><title>phpinfo()</title><h1>PHP Version 8.4.1</h1></html>",
    "/openapi.json": '{"openapi": "3.1.0", "info": {}, "paths": {}}',
    "/swagger.json": '{"swagger": "2.0", "paths": {}}',
    "/api-docs": '{"openapi": "3.0.0", "paths": {}}',
}


@pytest.fixture
def web():
    app = App()
    yield app
    app.server.shutdown()
    app.server.server_close()


def run(web, before=(), logged_in=(), others=None, **options):
    recorded = {BEFORE: list(before), ALICE: list(logged_in)}
    return check_well_known(Replayer(web.url, SECRET, pause=0, **options), recorded, others or {})


def found(result):
    return {r.path: r.verdict for r in result.results}


def test_there_is_an_example_of_every_address():
    assert list(EXAMPLES) == [address.path for address in ADDRESSES]


@pytest.mark.parametrize("path", EXAMPLES)
def test_the_real_thing_is_found(web, path):
    web.pages[path] = EXAMPLES[path]
    source = path.startswith(("/.git", "/.env"))
    assert found(run(web)) == {path: Verdict.CONFIRMED if source else Verdict.REVIEW}


@pytest.mark.parametrize("path", EXAMPLES)
@pytest.mark.parametrize(
    "text",
    [
        "welcome",
        "",
        "<!doctype html><title>Notes</title><p>Log in</p>",
        # Pages that write about these things.
        "<h1>Help</h1><pre>\n[core]\nref: refs/heads/main\nA=1\nB=2\n# HELP requests\n</pre>",
        '{"error": "no such page", "status": 404}',
    ],
)
def test_the_same_address_with_other_text_is_nothing(web, path, text):
    web.pages[path] = text
    result = run(web)
    assert result.results == []
    assert result.asked == 13


@pytest.mark.parametrize("status", [401, 403, 404, 302])
def test_a_refusal_is_closed(web, status):
    web.pages["/metrics"] = (status, {}, EXAMPLES["/metrics"])
    result = run(web)
    assert result.results == []
    assert "/metrics" in result.closed


def test_an_app_that_shows_the_same_page_everywhere_is_nothing(web):
    web.default = (200, {}, EXAMPLES["/metrics"])
    assert run(web).results == []


def test_what_the_browser_opened_is_left_to_the_first_check(web):
    web.pages = dict(EXAMPLES)
    before = [get("/openapi.json?v=1", started=1.0)]
    result = run(web, before=before, logged_in=[get("/metrics", COOKIE)])
    assert "/openapi.json" not in found(result)
    assert "/metrics" not in found(result)
    assert result.asked == 11


def test_an_open_address_with_a_link_on_the_start_page_is_found(web):
    # Check 1 calls these public, because the browser opened them before the login.
    web.pages = dict(EXAMPLES)
    before = [get("/.git/config", started=1.0), get("/metrics", started=1.0)]
    result = found(run(web, before=before, logged_in=[get("/metrics", COOKIE)]))
    assert result["/.git/config"] == Verdict.CONFIRMED
    assert result["/metrics"] == Verdict.REVIEW


def test_an_address_that_opened_only_after_the_login_is_left_to_the_first_check(web):
    web.pages = dict(EXAMPLES)
    before = [get("/metrics", started=1.0, status=401), get("/debug/vars?a=1", started=1.0)]
    logged_in = [get("/metrics", COOKIE), get("/debug/vars", COOKIE)]
    assert not {"/metrics", "/debug/vars"} & set(found(run(web, before, logged_in)))


def test_no_session_is_ever_sent(web):
    page = get("/", COOKIE, ("Authorization", "Bearer x"), ("Accept", "text/html"), started=1.0)
    run(web, before=[page], logged_in=[page])
    assert len(web.seen) == 13
    for _, headers in web.seen:
        assert not {"cookie", "authorization"} & set(headers)


def test_settings_are_named_but_their_values_are_never_shown(web):
    web.pages["/.env"] = ENV
    [result] = run(web).results
    assert "DB_PASSWORD, SECRET_KEY" in result.reason
    assert "hunter2" not in result.reason
    assert "abc" not in result.reason


def test_one_line_with_an_equals_sign_is_not_a_settings_file(web):
    web.pages["/.env"] = "error=not found"
    assert run(web).results == []


def test_an_address_without_an_answer_was_not_tested(web):
    web.pages["/metrics"] = (502, {"Server": "mitmproxy 1.0"}, "server closed connection")
    assert run(web).asked == 12


def test_another_part_of_the_app_is_asked_too(web):
    # An API on its own port is a server like any other, and often the one with the numbers.
    def metrics(request):
        there = request.headers["Host"] == "localhost:8000"
        return EXAMPLES["/metrics"] if there else (404, {}, "")

    web.pages["/metrics"] = metrics
    result = run(web, logged_in=[get("http://localhost:8000/notes", COOKIE)])
    assert found(result) == {"http://localhost:8000/metrics": Verdict.REVIEW}
    assert result.asked == 2 * len(ADDRESSES)


# --- Ports that the pages don't use -----------------------------------------

MONITOR = {"localhost:9090": ("monitor", 9090), "127.0.0.1:9090": ("monitor", 9090)}


def only_on(host, page):
    """Answer with `page` on one port, and with 404 on the others."""
    return lambda request: page if request.headers["Host"] == host else (404, {}, "")


def hosts_asked(web):
    return [headers["host"] for _, headers in web.seen]


def test_numbers_on_a_port_that_the_pages_do_not_use_are_found(web):
    web.pages["/metrics"] = only_on("localhost:9090", EXAMPLES["/metrics"])
    page = get("/", COOKIE, ("Authorization", "Bearer x"), ("Host", "127.0.0.1:1"), started=1.0)
    result = run(web, before=[page], logged_in=[page], others=MONITOR)
    assert found(result) == {"http://localhost:9090/metrics": Verdict.REVIEW}
    assert result.asked == 2 * len(ADDRESSES)
    assert hosts_asked(web).count("localhost:9090") >= len(ADDRESSES)
    for _, headers in web.seen:
        assert not {"cookie", "authorization"} & set(headers)


def test_a_port_that_shows_the_same_text_everywhere_is_nothing(web):
    web.default = only_on("localhost:9090", EXAMPLES["/metrics"])
    result = run(web, others=MONITOR)
    assert result.results == []
    # It did answer, so this is not the same as a port that we could not test.
    assert "http://localhost:9090/metrics" in result.closed


def test_a_port_that_never_answers_is_asked_once(web):
    def silent(request):
        if request.headers["Host"] == "localhost:9090":
            time.sleep(0.6)
        return 404, {}, ""

    web.default = silent
    others = {**MONITOR, "localhost:9100": ("quiet", 9100)}
    result = run(web, others=others, timeout=0.3)
    assert hosts_asked(web).count("localhost:9090") == 1
    assert not any("9090" in path for path in result.closed)
    # The next port still gets its turn.
    assert result.asked == 2 * len(ADDRESSES)


HTTPS_ONLY = [
    (400, {}, "Client sent an HTTP request to an HTTPS server.\n"),
    (301, {"Location": "https://localhost:9090/.git/config"}, ""),
    (308, {"Location": "HTTPS://localhost:9090/"}, ""),
]


@pytest.mark.parametrize("answer", HTTPS_ONLY)
def test_a_port_that_only_sends_us_to_https_is_not_called_closed(web, answer):
    # The proxy could not switch, for example because HTTPS is on another port.
    web.default = only_on("localhost:9090", answer)
    result = run(web, others=MONITOR)
    assert hosts_asked(web).count("localhost:9090") == 1
    assert not any("9090" in path for path in result.closed)
    assert result.asked == len(ADDRESSES)


class SwitchesToHttps:
    """Like our proxy with a port that only speaks HTTPS: one 502, and HTTPS from then on."""

    def __init__(self, pages):
        self.pages, self.switched = pages, False

    def __call__(self, request):
        if request.headers["Host"] != "localhost:9090":
            return 404, {}, ""
        if not self.switched:
            self.switched = True
            return 502, {"Server": "mitmproxy"}, "switching to HTTPS"
        status, headers, body = self.pages.get(request.path, (404, {}, ""))
        return status, {**headers, "X-Unlatched-Https": "1"}, body


def test_a_port_that_only_speaks_https_is_asked_everything(web):
    # The first address is the one that gets the 502, so that one must not be lost.
    git, metrics = "/.git/config", "/metrics"
    web.default = SwitchesToHttps({path: (200, {}, EXAMPLES[path]) for path in (git, metrics)})
    result = run(web, others=MONITOR)
    assert found(result) == {
        f"http://localhost:9090{git}": Verdict.CONFIRMED,
        f"http://localhost:9090{metrics}": Verdict.REVIEW,
    }
    assert result.asked == 2 * len(ADDRESSES)


def test_a_port_that_only_speaks_https_and_shows_nothing_is_closed(web):
    web.default = SwitchesToHttps({})
    result = run(web, others=MONITOR)
    assert result.results == []
    assert "http://localhost:9090/.git/config" in result.closed
    assert result.asked == 2 * len(ADDRESSES)


@pytest.mark.parametrize(
    "answer", [(400, {}, "Bad host"), (301, {"Location": "https://app.example.com/"}, "")]
)
def test_a_port_that_refuses_us_over_https_too_is_not_called_closed(web, answer):
    # It can want another name or a certificate from us, and then all of them can still be open.
    web.default = SwitchesToHttps({address.path: answer for address in ADDRESSES})
    result = run(web, others=MONITOR)
    assert not any("9090" in path for path in result.closed)
    assert result.asked == len(ADDRESSES)


TO_HTTPS = [("location", "https://localhost:9090/a")]
NO_ANSWER = (502, {"Server": "mitmproxy 1.0"}, "")


@pytest.mark.parametrize(
    ("tried", "answer"),
    [
        ({"status": 400}, HTTPS_ONLY[0]),
        ({"status": 301, "response_headers": TO_HTTPS}, HTTPS_ONLY[1]),
        ({"status": None}, NO_ANSWER),
    ],
)
def test_a_port_that_did_not_work_for_the_pages_is_not_called_closed(web, tried, answer):
    web.default = only_on("localhost:9090", answer)
    page = get("http://localhost:9090/a", COOKIE, **tried)
    result = run(web, logged_in=[page], others=MONITOR)
    assert {path for path, h in web.seen if h["host"] == "localhost:9090"} == {"/.git/config"}
    assert not any("9090" in path for path in result.closed)
    assert result.asked == len(ADDRESSES)


@pytest.mark.parametrize("answer", [*HTTPS_ONLY, NO_ANSWER])
def test_one_address_that_needs_https_is_not_called_closed(web, answer):
    web.pages["/metrics"] = only_on("localhost:9090", answer)
    result = run(web, others=MONITOR)
    assert "http://localhost:9090/metrics" not in result.closed
    assert "http://localhost:9090/.env" in result.closed
    assert result.asked == 2 * len(ADDRESSES) - 1


@pytest.mark.parametrize("status", [200, 302, 401, 403, 404, 500])
@pytest.mark.parametrize("answer", HTTPS_ONLY)
def test_a_part_that_gave_the_pages_a_real_answer_is_asked_everything(web, status, answer):
    # There we know that plain HTTP works.
    web.default = only_on("localhost:9090", answer)
    pages = [get("http://localhost:9090/a", status=s) for s in (400, status, None)]
    result = run(web, logged_in=pages, others=MONITOR)
    assert result.asked == 2 * len(ADDRESSES)


def test_a_container_is_asked_on_the_address_that_works(web):
    # Some apps answer 400 if they don't know the address in `Host`.
    web.default = only_on("127.0.0.1:9090", HTTPS_ONLY[0])
    pages = [get("http://127.0.0.1:9090/a", status=400), get("http://localhost:9090/a")]
    result = run(web, logged_in=pages, others=MONITOR)
    assert "http://localhost:9090/metrics" in result.closed
    assert result.asked == 2 * len(ADDRESSES)


@pytest.mark.parametrize("place", ["/login", "http://localhost:9090/login?next=https://a"])
def test_a_port_that_sends_everyone_to_its_login_page_is_closed(web, place):
    web.default = only_on("localhost:9090", (302, {"Location": place}, ""))
    result = run(web, others=MONITOR)
    assert "http://localhost:9090/metrics" in result.closed
    assert result.asked == 2 * len(ADDRESSES)


@pytest.mark.parametrize("used", ["localhost:8000", "127.0.0.1:8000", "localhost:8001"])
def test_a_container_that_the_pages_use_is_not_asked_twice(web, used):
    # One container can have two published ports, and each of those has two addresses.
    names = ["localhost:8000", "127.0.0.1:8000", "localhost:8001", "127.0.0.1:8001"]
    others = dict.fromkeys(names, ("api", 80))
    web.pages["/metrics"] = EXAMPLES["/metrics"]
    opened = [get(f"http://{used}/notes", COOKIE), get("/metrics", COOKIE)]
    result = run(web, logged_in=opened, others=others)
    assert found(result) == {f"http://{used}/metrics": Verdict.REVIEW}
    assert result.asked == 2 * len(ADDRESSES) - 1


def test_a_port_that_is_published_twice_is_asked_once(web):
    web.pages["/metrics"] = EXAMPLES["/metrics"]
    others = {**MONITOR, "localhost:9091": ("monitor", 9090)}
    result = run(web, logged_in=[get("/metrics", COOKIE)], others=others)
    assert found(result) == {"http://localhost:9090/metrics": Verdict.REVIEW}
    assert result.asked == 2 * len(ADDRESSES) - 1


def test_what_the_browser_opened_on_another_address_of_the_same_port_is_not_reported_twice(web):
    web.pages["/metrics"] = EXAMPLES["/metrics"]
    others = {"localhost:8000": ("api", 80), "127.0.0.1:8000": ("api", 80)}
    opened = [get("/metrics"), get("http://localhost:8000/metrics"), get("http://127.0.0.1:8000/")]
    assert run(web, logged_in=opened, others=others).results == []
