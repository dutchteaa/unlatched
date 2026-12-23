"""Check 6: a few addresses that scanners try first on every new server."""

import pytest
from test_replay import ALICE, BEFORE, COOKIE, App, get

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


def run(web, before=(), logged_in=()):
    recorded = {BEFORE: list(before), ALICE: list(logged_in)}
    return check_well_known(Replayer(web.url, pause=0), recorded)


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


@pytest.mark.parametrize("status", [401, 403, 404, 302, 500])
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
