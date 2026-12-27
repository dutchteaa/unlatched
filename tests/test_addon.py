"""The redirect rule. The rest of the addon is tested inside the real proxy in test_start.py."""

import asyncio
import json
import socket
import sys
import zlib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from unlatched import addon
from unlatched.addon import Scanner, Unlatched, browser_value, canary_png, leads_away, request_value
from unlatched.record import RecordingError, load_recording

HOST = "127.0.0.1:4000"
SECRET = "5ec2e7" * 8


@pytest.mark.parametrize(
    "location",
    [
        "/login",
        "login?next=//evil.example.com",
        "?page=2",
        "#top",
        "",
        "http://127.0.0.1:4000/login",
        "HTTP://127.0.0.1:4000",
        "https://127.0.0.1:4000/login",
        "//127.0.0.1:4000/login",
    ],
)
def test_redirects_inside_the_sandbox_are_allowed(location):
    assert not leads_away(location, HOST)


@pytest.mark.parametrize(
    "location",
    [
        "https://live.example.com/login",
        "//live.example.com/login",
        # The same machine on another port can be the live app.
        "http://127.0.0.1/login",
        "http://127.0.0.1:8080/login",
        "http://127.0.0.1:4000@live.example.com/",
        "http://127.0.0.1:4000.example.com/",
        # Browsers read all of these as another host too.
        "/\\live.example.com",
        "\\\\live.example.com",
        " //live.example.com",
        "/\t/live.example.com",
        "https:live.example.com",
        "https:/live.example.com",
        "http:///live.example.com",
        "myapp://login",
        "http://[broken",
    ],
)
def test_redirects_to_another_host_are_blocked(location):
    assert leads_away(location, HOST)


def test_the_parts_of_one_app_can_send_the_automatic_browser_to_each_other():
    places = {"localhost:3000", "localhost:8000"}
    assert not leads_away("http://localhost:3000/", "localhost:8000", places)
    assert leads_away("http://localhost:9000/", "localhost:8000", places)
    assert leads_away("http://live.example.com/", "localhost:8000", places)
    # Someone's own browser is on our address, and there port 3000 can be the live app.
    assert leads_away("http://localhost:3000/", HOST, places)


# --- An app in more than one part -------------------------------------------


@pytest.fixture
def proxy(monkeypatch, tmp_path):
    monkeypatch.setenv("UNLATCHED_UPSTREAM", "web:80")
    monkeypatch.setenv(
        "UNLATCHED_PLACES", '{"localhost:3000": ["web", 80], "localhost:8000": ["api", 5000]}'
    )
    monkeypatch.setenv("UNLATCHED_CANARY", CANARY)
    monkeypatch.setenv("UNLATCHED_RECORDING", str(tmp_path / "requests.jsonl"))
    monkeypatch.setenv("UNLATCHED_NETWORK", "172.30.0.0/16")
    monkeypatch.setenv("UNLATCHED_SECRET", SECRET)
    mitmproxy = ModuleType("mitmproxy")
    make = lambda status, text="", headers=(): SimpleNamespace(  # noqa: E731
        status_code=status, content=text, headers=Headers(headers), stream=None, raw_content=b""
    )
    mitmproxy.http = SimpleNamespace(Response=SimpleNamespace(make=make))
    monkeypatch.setitem(sys.modules, "mitmproxy", mitmproxy)
    addon = Unlatched()
    yield addon
    addon.recording.close()


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    """The addresses that Docker knows. A test can change them."""
    names = {"web": ["172.30.0.3"], "api": ["172.30.0.4"]}

    def getaddrinfo(name, port, *args, **kwargs):
        if name not in names:
            raise socket.gaierror("no such name")
        kind = socket.AF_INET, socket.SOCK_STREAM, 6, ""
        return [(*kind, (address, port)) for address in names[name]]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return names


class Request(SimpleNamespace):
    """Like mitmproxy, this changes the header when you choose another server."""

    is_http2 = False

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name == "host" and "headers" in vars(self):
            self.headers["Host"] = value


def ask(proxy, host, method="GET", path="/notes?a=1", client="172.31.0.1", **headers):
    request = Request(
        scheme="http", host="web", port=80, method=method, path=path, timestamp_start=1.0
    )
    request.headers = Headers({"Host": host, **headers})
    request.get_content = lambda strict: b""
    flow = SimpleNamespace(id=host, metadata={}, request=request, response=None)
    flow.client_conn = SimpleNamespace(peername=(client, 40000))
    flow.killed = False
    flow.kill = lambda: vars(flow).update(killed=True)
    asyncio.run(proxy.requestheaders(flow))
    proxy.request(flow)
    proxy.recording.flush()
    lines = [json.loads(line) for line in Path(proxy.recording.name).read_text().splitlines()]
    return flow, [line["path"] for line in lines if "path" in line]


class Headers(dict):
    def _key(self, name):
        return next((key for key in self if key.lower() == name.lower()), name)

    def __contains__(self, name):
        return super().__contains__(self._key(name))

    def __getitem__(self, name):
        return super().__getitem__(self._key(name))

    def __setitem__(self, name, value):
        existing = self._key(name)
        if existing != name:
            super().pop(existing, None)
        super().__setitem__(name, value)

    def get(self, name, default=None):
        return super().get(self._key(name), default)

    def pop(self, name, *args):
        return super().pop(self._key(name), *args)

    def set_all(self, name, values):
        [self[name]] = values  # these tests never have the same header twice

    def items(self, multi=False):
        return super().items()

    def get_all(self, name):
        return [self[name]] if name in self else []


@pytest.mark.parametrize("host", ["127.0.0.1:4000", "localhost:3000", "localhost:9999"])
def test_most_requests_go_to_the_part_that_we_open(proxy, host):
    flow, recorded = ask(proxy, host)
    assert (flow.request.host, flow.request.port) == ("172.30.0.3", 80)
    # The app must see the address that the browser used.
    assert flow.request.headers["Host"] == host
    assert recorded == ["/notes?a=1"]


def test_an_address_of_another_part_leads_to_its_own_container(proxy):
    flow, recorded = ask(proxy, "localhost:8000")
    assert (flow.request.host, flow.request.port) == ("172.30.0.4", 5000)
    # The app must see the address that the browser used.
    assert flow.request.headers["Host"] == "localhost:8000"
    assert recorded == ["http://localhost:8000/notes?a=1"]


def test_the_question_that_a_browser_asks_first_is_not_a_request_of_the_app(proxy):
    question = {"Access-Control-Request-Method": "POST"}
    assert ask(proxy, "localhost:8000", "OPTIONS", **question)[1] == []
    assert len(ask(proxy, "localhost:8000", "OPTIONS")[1]) == 1


def problem(proxy, *address):
    """Return why the proxy doesn't connect to this address, if it doesn't."""
    data = SimpleNamespace(server=SimpleNamespace(address=address, error=None))
    proxy.server_connect(data)
    return data.server.error


def test_the_proxy_only_connects_to_the_parts_of_the_app(proxy):
    # Nothing before we looked up where a part is.
    assert problem(proxy, "172.30.0.3", 80)
    ask(proxy, HOST)
    ask(proxy, "localhost:8000")
    assert problem(proxy, "172.30.0.3", 80) is None
    assert problem(proxy, "172.30.0.4", 5000) is None
    assert problem(proxy, "172.30.0.4", 22)
    assert problem(proxy, "192.0.2.1", 80)
    assert problem(proxy, "192.0.2.1", 443)
    # A name can lead to another address by the time that someone looks it up again.
    assert problem(proxy, "web", 80)


@pytest.mark.parametrize(
    "addresses",
    [
        ["172.17.0.1"],  # the live app on this machine
        ["192.168.1.10"],
        ["127.0.0.1"],
        ["172.31.0.3"],
        ["172.30.0.3", "192.168.1.10"],  # not clear which one it is
        [],
    ],
)
def test_a_name_that_leads_outside_the_sandbox_is_not_followed(proxy, dns, addresses):
    dns["web"] = addresses
    flow, recorded = ask(proxy, HOST)
    assert problem(proxy, flow.request.host, flow.request.port)
    for address in addresses:
        assert problem(proxy, address, 80)
    # It stays in the recording, as a request that nobody answered.
    assert recorded == ["/notes?a=1"]


def test_an_app_that_stopped_is_not_looked_for_somewhere_else(proxy, dns):
    ask(proxy, HOST)
    del dns["web"]
    flow, _ = ask(proxy, HOST)
    assert problem(proxy, flow.request.host, flow.request.port)


def test_an_app_that_starts_again_can_have_another_address(proxy, dns):
    ask(proxy, HOST)
    dns["web"] = ["172.30.0.9"]
    flow, _ = ask(proxy, HOST)
    assert flow.request.host == "172.30.0.9"
    assert problem(proxy, "172.30.0.9", 80) is None


def test_our_own_files_need_no_app(proxy, dns):
    dns.clear()
    request = Request(host="web", port=80, method="GET", path="/__unlatched__/canary.txt")
    request.headers = Headers({"Host": HOST})
    asyncio.run(proxy.requestheaders(SimpleNamespace(id="1", metadata={}, request=request)))
    assert request.host == "web"


RUN = "0123456789ab"
BROWSER = f"unlatched-{RUN}-browser.unlatched-{RUN}_app"


@pytest.mark.parametrize(
    ("address", "name", "welcome"),
    [
        ("172.30.0.7", BROWSER, True),
        ("172.31.0.1", None, True),  # the browser of the user comes from the other network
        ("172.30.0.3", f"unlatched-{RUN}-web-1.unlatched-{RUN}_app", False),
        ("172.30.0.3", None, False),
        # IPv6 is off in the sandbox, but don't depend on that.
        ("fe80::3", None, False),
        ("::ffff:172.30.0.3", None, False),
        # What the app can call its own services.
        ("172.30.0.3", f"unlatched-{RUN}-browser-1.unlatched-{RUN}_app", False),
        ("172.30.0.3", f"{BROWSER}-1.unlatched-{RUN}_app", False),
        ("172.30.0.3", f"unlatched-ba9876543210-browser.unlatched-{RUN}_app", False),
    ],
)
def test_the_app_itself_can_not_use_our_proxy(proxy, monkeypatch, address, name, welcome):
    def gethostbyaddr(asked):
        if asked != address or not name:
            raise socket.herror("no such address")
        return name, [], [asked]

    monkeypatch.setattr(socket, "gethostbyaddr", gethostbyaddr)
    client = SimpleNamespace(peername=(address, 40000), error=None)
    asyncio.run(proxy.client_connected(client))
    assert (client.error is None) == welcome


def test_without_the_network_of_the_app_there_is_no_proxy(proxy, monkeypatch):
    monkeypatch.delenv("UNLATCHED_NETWORK")
    with pytest.raises(KeyError):
        Unlatched()


# --- What the browser sends -------------------------------------------------


def upload(proxy, *parts, path="/files", **headers):
    """Send this in parts, like mitmproxy. Return what the app gets, and what we record."""
    flow, _ = ask(proxy, HOST, "POST", path=path, **headers)
    passed_on = [flow.request.stream(part) for part in [*parts, b""]]
    lines = [json.loads(line) for line in Path(proxy.recording.name).read_text().splitlines()]
    known = {}
    for line in lines:
        known.update(line)
    return b"".join(passed_on), known


def test_an_upload_is_passed_on_in_parts(proxy):
    half = len(CANARY) // 2
    parts = b"a" * 1000, CANARY[:half].encode(), CANARY[half:].encode(), b"b" * 1000
    received, known = upload(proxy, *parts)
    assert received == b"".join(parts)
    assert known["canary_sent"]
    assert (known["method"], known["path"], known["started"]) == ("POST", "/files", 1.0)


def test_an_upload_without_the_canary_is_nothing_special(proxy):
    assert not upload(proxy, b"abc", CANARY[:-1].encode())[1]["canary_sent"]
    assert upload(proxy, b"abc", path=f"/files/{CANARY}")[1]["canary_sent"]


def test_an_upload_that_is_packed_is_looked_at_too(proxy):
    # We can only unpack it in one piece, so mitmproxy keeps this one.
    flow, _ = ask(proxy, HOST, "POST", **{"Content-Encoding": "gzip"})
    assert not getattr(flow.request, "stream", None)
    flow.request.get_content = lambda strict: f"text={CANARY}".encode()
    proxy.request(flow)
    assert json.loads(Path(proxy.recording.name).read_text().splitlines()[-1])["canary_sent"]


@pytest.mark.parametrize(("host", "path"), [("evil.example", "/"), (HOST, "/__unlatched__/x")])
def test_what_is_not_for_the_app_never_starts_to_leave(proxy, host, path):
    flow, recorded = ask(proxy, host, "POST", path=path)
    assert not getattr(flow.request, "stream", None)
    assert flow.response.status_code in (403, 404)
    assert recorded == []


# --- HTTPS containers -------------------------------------------------------


def answer(proxy, flow, status=200, text="ok", **headers):
    flow.response = SimpleNamespace(
        status_code=status,
        reason="OK",
        headers=Headers(headers),
        text=text,
        raw_content=text.encode(),
        stream=None,
    )
    asyncio.run(proxy.responseheaders(flow))
    proxy.response(flow)
    return flow.response


def fail(proxy, flow):
    asyncio.run(proxy.error(flow))


def spy_tls(monkeypatch, proxy, result):
    """Replace the TLS handshake with a stub and return the containers it was called for."""
    probed = []

    async def probe(container):
        probed.append(container)
        return result(container) if callable(result) else result

    monkeypatch.setattr(proxy, "speaks_tls", probe)
    return probed


def test_a_plain_app_never_triggers_a_tls_handshake_even_after_a_later_400(proxy, monkeypatch):
    probed = spy_tls(monkeypatch, proxy, True)
    flow, _ = ask(proxy, HOST)
    assert answer(proxy, flow, 200).status_code == 200
    assert probed == []
    # A later 400 from the app is normal and must not switch the container to HTTPS.
    later, _ = ask(proxy, HOST)
    assert later.request.scheme == "http"
    assert answer(proxy, later, 400, "bad input").status_code == 400
    assert probed == []
    next_flow, _ = ask(proxy, HOST)
    assert next_flow.request.scheme == "http"


@pytest.mark.parametrize(
    ("status", "headers"),
    [
        (400, {}),
        (301, {"Location": f"https://{HOST}/"}),
        (302, {"Location": f"HTTPS://{HOST}/login"}),
        (308, {"Location": "https://localhost:3000/"}),
    ],
)
def test_a_400_or_redirect_to_https_switches_an_https_container_after_502(
    proxy, monkeypatch, status, headers
):
    probed = spy_tls(monkeypatch, proxy, True)
    first, _ = ask(proxy, HOST)
    response = answer(proxy, first, status, **headers)
    assert probed == [("web", 80)]
    assert response.status_code == 502
    assert response.headers["Server"].startswith("mitmproxy")
    # The next request goes over HTTPS by itself.
    second, _ = ask(proxy, HOST)
    assert second.request.scheme == "https"
    assert answer(proxy, second, 200).status_code == 200
    assert probed == [("web", 80)]


def test_a_slow_plain_request_that_finishes_after_switching_to_https_also_gets_502(
    proxy, monkeypatch
):
    probed = spy_tls(monkeypatch, proxy, True)
    # Two requests start at the same time, before the container is known to be HTTPS.
    fast, _ = ask(proxy, HOST, path="/fast")
    slow, _ = ask(proxy, HOST, path="/slow")
    assert fast.request.scheme == "http"
    assert slow.request.scheme == "http"

    assert answer(proxy, fast, 400).status_code == 502
    assert probed == [("web", 80)]
    # The slow one gets its 400 after the switch: it must also get 502 and not be recorded.
    assert answer(proxy, slow, 400).status_code == 502
    assert probed == [("web", 80)]
    assert not any("status" in line for line in recorded_lines(proxy))

    # A late plain-HTTP 200 must not undo the switch to HTTPS.
    late_ok, _ = ask(proxy, HOST, path="/late")
    late_ok.metadata["https"] = False
    assert answer(proxy, late_ok, 200).status_code == 200
    assert proxy.schemes[("web", 80)] == "https"

    # A real 400 over HTTPS is passed through normally.
    over_https, _ = ask(proxy, HOST, path="/bad")
    assert over_https.request.scheme == "https"
    assert answer(proxy, over_https, 400, "bad input").status_code == 400


def test_a_failed_handshake_after_a_real_answer_marks_the_container_plain(proxy, monkeypatch):
    probed = spy_tls(monkeypatch, proxy, False)
    first, _ = ask(proxy, HOST)
    response = answer(proxy, first, 400, "bad request")
    assert probed == [("web", 80)]
    assert response.status_code == 400
    # Already known to be plain, so a second 400 does not probe again.
    second, _ = ask(proxy, HOST)
    assert second.request.scheme == "http"
    assert answer(proxy, second, 400).status_code == 400
    assert probed == [("web", 80)]


def test_no_answer_switches_an_https_container_when_the_handshake_works(proxy, monkeypatch):
    probed = spy_tls(monkeypatch, proxy, True)
    first, _ = ask(proxy, HOST)
    fail(proxy, first)
    assert probed == [("web", 80)]
    second, _ = ask(proxy, HOST)
    assert second.request.scheme == "https"


def test_no_answer_and_failed_handshake_keeps_the_container_unknown(proxy, monkeypatch):
    ready = [False]
    probed = spy_tls(monkeypatch, proxy, lambda _: ready[0])
    # The app may still be starting, so failing once must not lock it to plain HTTP.
    first, _ = ask(proxy, HOST)
    fail(proxy, first)
    assert probed == [("web", 80)]
    ready[0] = True
    second, _ = ask(proxy, HOST)
    assert second.request.scheme == "http"
    fail(proxy, second)
    assert probed == [("web", 80), ("web", 80)]
    third, _ = ask(proxy, HOST)
    assert third.request.scheme == "https"


def test_our_own_canary_files_do_not_mark_the_app_as_plain(proxy, monkeypatch):
    probed = spy_tls(monkeypatch, proxy, True)
    request = Request(
        scheme="http",
        host="web",
        port=80,
        method="GET",
        path="/__unlatched__/canary.txt",
        timestamp_start=1.0,
    )
    request.headers = Headers({"Host": HOST})
    ours = SimpleNamespace(id="ours", metadata={}, request=request, response=None)
    asyncio.run(proxy.requestheaders(ours))
    # Simulate mitmproxy calling responseheaders for a response set in request().
    answer(proxy, ours, 200, CANARY)
    first, _ = ask(proxy, HOST)
    assert answer(proxy, first, 400).status_code == 502
    assert probed == [("web", 80)]


def test_each_container_remembers_its_own_scheme(proxy, monkeypatch):
    probed = spy_tls(monkeypatch, proxy, lambda c: c == ("api", 5000))
    web, _ = ask(proxy, HOST)
    assert answer(proxy, web, 200).status_code == 200
    api, _ = ask(proxy, "localhost:8000")
    assert answer(proxy, api, 400).status_code == 502
    assert probed == [("api", 5000)]
    assert ask(proxy, HOST)[0].request.scheme == "http"
    assert ask(proxy, "localhost:8000")[0].request.scheme == "https"


@pytest.fixture
def handshakes(monkeypatch):
    """Every connection for a handshake: where it goes, and the name that it asks for."""
    made = []

    async def open_connection(host, port, *, ssl, server_hostname=None):
        made.append(((host, port), server_hostname or host))
        return None, SimpleNamespace(close=lambda: None, wait_closed=closed)

    async def closed():
        pass

    monkeypatch.setattr(asyncio, "open_connection", open_connection)
    return made


def test_the_tls_handshake_goes_to_the_address_that_we_checked(proxy, handshakes):
    assert asyncio.run(proxy.speaks_tls(("web", 80)))
    # The app can choose its certificate by name, so it still has to see the name.
    assert handshakes == [(("172.30.0.3", 80), "web")]


@pytest.mark.parametrize("addresses", [["172.17.0.1"], ["172.30.0.3", "192.168.1.10"], []])
def test_the_tls_handshake_never_follows_a_name_out_of_the_sandbox(
    proxy, dns, handshakes, addresses
):
    dns["web"] = addresses
    # The whole way: a request without an answer is what makes the proxy try a handshake.
    flow, _ = ask(proxy, HOST)
    fail(proxy, flow)
    assert handshakes == []
    assert proxy.schemes == {}


def test_an_https_app_that_starts_again_on_another_address_is_still_https(proxy, dns, handshakes):
    first, _ = ask(proxy, HOST)
    assert answer(proxy, first, 400).status_code == 502
    dns["web"] = ["172.30.0.9"]
    again, _ = ask(proxy, HOST)
    assert (again.request.scheme, again.request.host) == ("https", "172.30.0.9")
    assert len(handshakes) == 1


def test_an_https_app_sees_its_own_name_and_not_its_address(proxy):
    ask(proxy, HOST)
    ask(proxy, "localhost:8000")
    for address, name in ((("172.30.0.3", 80), "web"), (("172.30.0.4", 5000), "api")):
        server = SimpleNamespace(address=address, sni=address[0], error=None)
        proxy.server_connect(SimpleNamespace(server=server))
        assert (server.sni, server.error) == (name, None)


def test_the_tls_handshake_never_connects_outside_the_sandbox(proxy, monkeypatch):
    async def forbidden(*args, **kwargs):
        raise AssertionError("connected outside the sandbox")

    monkeypatch.setattr(asyncio, "open_connection", forbidden)
    assert not asyncio.run(proxy.speaks_tls(("192.0.2.1", 443)))
    assert not asyncio.run(proxy.speaks_tls(("api", 22)))


# --- Whose request it is ----------------------------------------------------


def page_after(flow, *chunks):
    """Return what a visitor gets while these pieces of the page come in from the app."""
    return b"".join(flow.response.stream(chunk) for chunk in (*chunks, b"")).decode()


REAL = {"X-Unlatched-Replay": request_value(SECRET)}
BROWSER = {"X-Unlatched-Replay": browser_value(SECRET)}


def test_only_our_own_requests_are_left_out_of_the_recording(proxy):
    assert ask(proxy, HOST, **REAL)[1] == []
    assert ask(proxy, HOST, **BROWSER)[1] == []
    # An app can send these from a script on its page, and then we would never test that address.
    real = request_value(SECRET)
    wrong = ["1", "", real[:-1], real.upper(), f"{real}, 1", SECRET]
    for number, value in enumerate(wrong, 1):
        flow, recorded = ask(proxy, HOST, **{"X-Unlatched-Replay": value})
        assert len(recorded) == number
        assert "X-Unlatched-Replay" not in flow.request.headers


def test_every_answer_to_a_replay_proves_that_it_comes_through_our_proxy(proxy):
    make_plain(proxy)
    for status in (200, 302, 404, 500, 502):
        flow, _ = ask(proxy, HOST, **REAL)
        # The app can't make one up.
        response = answer(proxy, flow, status, **{"X-Unlatched-Answer": "made up"})
        assert response.headers["X-Unlatched-Answer"] == SECRET


def test_nothing_that_we_send_is_what_we_expect_back():
    # If our proxy stops, another program can get its port and our next request. It may not learn
    # from that what to answer.
    assert len({SECRET, request_value(SECRET), browser_value(SECRET)}) == 3


def test_nobody_else_ever_sees_the_secret(proxy):
    make_https(proxy)
    ours = ("X-Unlatched-Answer", "X-Unlatched-Https", "X-Unlatched-Blocked")
    # Pages of the app run in the browser, and a script can read the headers of an answer.
    for headers in ({}, BROWSER, {"X-Unlatched-Replay": "1"}):
        flow, _ = ask(proxy, HOST, **headers)
        response = answer(proxy, flow, 200, **dict.fromkeys(ours, "made up"))
        assert not any(name in response.headers for name in ours)
        assert SECRET not in str(flow.request.headers) + str(response.headers)
    assert SECRET not in Path(proxy.recording.name).read_text()
    # Nobody can get it back from the value of the browser.
    assert SECRET not in browser_value(SECRET)
    assert len(browser_value(SECRET)) == 64


def test_a_page_that_the_proxy_makes_while_it_switches_is_not_an_answer(proxy, monkeypatch):
    spy_tls(monkeypatch, proxy, True)
    flow, _ = ask(proxy, HOST, **REAL)
    response = answer(proxy, flow, 400)
    assert response.status_code == 502
    assert response.headers["Server"].startswith("mitmproxy")
    assert "X-Unlatched-Answer" not in response.headers


def test_there_is_no_proxy_without_a_secret(proxy, monkeypatch):
    # Without one, a request that has no header at all would look like ours.
    monkeypatch.setenv("UNLATCHED_SECRET", "")
    with pytest.raises(ValueError):
        Unlatched()


def test_only_a_real_replay_sees_where_a_redirect_leads(proxy):
    make_plain(proxy)
    away = {"Location": "http://live.example.com/"}
    assert answer(proxy, ask(proxy, HOST, **REAL)[0], 302, **away).status_code == 302
    # The browser would follow it, and its own header can go along.
    for headers in ({}, BROWSER):
        flow, _ = ask(proxy, HOST, **headers)
        response = answer(proxy, flow, 302, **away)
        assert response.status_code == 403
        assert "Location" not in response.headers


# --- What the proxy refuses -------------------------------------------------


@pytest.mark.parametrize(
    "host",
    [
        *("evil.example", "evil.example:4000", "127.0.0.1.evil.example:4000", "localhost.evil:1"),
        *("evil@127.0.0.1:4000", "unlatched-proxy:8080", "192.168.1.2:4000", "", "127.0.0.1:x"),
        *("0.0.0.0:4000", "127.0.0.2:4000", "app.localhost:4000"),
    ],
)
@pytest.mark.parametrize("headers", [{}, REAL])
def test_only_our_own_addresses_get_an_answer(proxy, host, headers):
    # A website can let its own name lead to this computer, and then use the app of the sandbox.
    flow, recorded = ask(proxy, host, **headers)
    assert flow.response.status_code == 403
    assert flow.request.host == "web"  # nobody looked up where the app is
    assert recorded == []
    asyncio.run(proxy.responseheaders(flow))
    proxy.response(flow)
    assert flow.response.status_code == 403
    assert Path(proxy.recording.name).read_text() == ""
    assert proxy.schemes == {}


@pytest.mark.parametrize("host", ["127.0.0.1:9999", "localhost", "LOCALHOST:4000", "[::1]:4000"])
def test_people_can_use_another_port_of_their_own_computer(proxy, host):
    # With `ssh -L`, they choose that port themselves.
    flow, recorded = ask(proxy, host)
    assert flow.response is None
    assert len(recorded) == 1


@pytest.mark.parametrize("path", ["@192.0.2.1/x", "http://192.0.2.1/x", "x", "", "*"])
def test_an_address_that_no_browser_sends_is_refused(proxy, path):
    flow, recorded = ask(proxy, HOST, path=path)
    assert flow.response.status_code == 403
    assert recorded == []


OPEN_PATH = "/__unlatched__/open"
IN_THE_SANDBOX = "172.30.0.7"  # only our own browser gets this far, see `client_connected`


@pytest.fixture
def busy(proxy, monkeypatch):
    """The proxy while the automatic browser does the work."""
    monkeypatch.setenv("UNLATCHED_ONLY_BROWSER", "1")
    addon = Unlatched()
    yield addon
    addon.recording.close()


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("path", ["/", "/notes/1", "/__unlatched__/canary.txt", OPEN_PATH])
@pytest.mark.parametrize("headers", [{}, BROWSER, {"X-Unlatched-Replay": SECRET}])
def test_nobody_else_can_use_the_app_during_the_test(busy, method, path, headers):
    # They would open private pages, make an account or log out, and we would think it was us.
    for _ in range(2):  # the first one didn't open anything either
        flow, recorded = ask(busy, HOST, method, path, **headers)
        assert flow.response.status_code == 403
        assert flow.request.host == "web"  # nobody looked up where the app is
        assert recorded == []


def test_our_own_requests_and_our_browser_still_get_an_answer_during_the_test(busy):
    assert ask(busy, HOST, **REAL)[0].response is None
    flow, recorded = ask(busy, HOST, client=IN_THE_SANDBOX)
    assert flow.response is None
    assert recorded == ["/notes?a=1"]


def test_only_we_can_let_people_in(busy):
    # A page of the app can know the value of the browser, but that one is not enough.
    who = {"client": IN_THE_SANDBOX, **BROWSER}
    assert ask(busy, HOST, "POST", OPEN_PATH, **who)[0].response.status_code == 404
    # An app can send us to this address, and then we ask for it with a GET.
    assert ask(busy, HOST, path=OPEN_PATH, **REAL)[0].response.status_code == 404
    assert ask(busy, HOST)[0].response.status_code == 403
    flow, _ = ask(busy, HOST, "POST", OPEN_PATH, **REAL)
    asyncio.run(busy.responseheaders(flow))
    assert flow.response.status_code == 200
    assert flow.response.headers["X-Unlatched-Answer"] == SECRET
    flow, recorded = ask(busy, HOST)
    assert flow.response is None
    assert recorded == ["/notes?a=1"]


def test_only_we_can_choose_another_test_text(busy):
    new = "unlatched-7e57ed00"
    who = {"client": IN_THE_SANDBOX, **BROWSER}
    ask(busy, HOST, "POST", f"{OPEN_PATH}?{new}", **who)
    ask(busy, HOST, path=f"{OPEN_PATH}?{new}", **REAL)
    ask(busy, HOST, "POST", OPEN_PATH, **REAL)  # this only opens the door
    text = "/__unlatched__/canary.txt"
    assert ask(busy, HOST, path=text)[0].response.content == CANARY.encode()
    ask(busy, HOST, "POST", f"{OPEN_PATH}?{new}", **REAL)
    # The files, their name, and what we look for.
    answer = ask(busy, HOST, path=text)[0].response
    assert answer.content == new.encode() and f"{new}.txt" in answer.headers["Content-Disposition"]
    picture = ask(busy, HOST, path="/__unlatched__/canary.png")[0].response.content
    assert new.encode() in picture and CANARY.encode() not in picture
    assert busy.canary == new


@pytest.mark.parametrize(
    ("body", "ends"),
    [
        ({"Content-Length": "9999999999"}, True),
        ({"Transfer-Encoding": "chunked"}, True),
        ({"Content-Length": "0"}, False),
        ({}, False),
    ],
)
def test_nobody_can_fill_our_memory_with_an_upload_that_we_refuse(busy, proxy, body, ends):
    # mitmproxy only answers after it has everything, and keeps all of that in its memory.
    refused = [
        ask(busy, HOST, "POST", **body),  # a stranger during the test
        ask(proxy, "evil.example", "POST", **body),
        ask(proxy, HOST, "POST", Origin="https://evil.example", **body),
        ask(proxy, HOST, "POST", "/__unlatched__/canary.txt", client=IN_THE_SANDBOX, **body),
    ]
    assert [flow.killed for flow, _ in refused] == [ends] * 4
    # What the app gets, we pass on in parts.
    assert not ask(proxy, HOST, "POST", **body)[0].killed


def test_a_refused_request_without_the_size_of_its_body_ends_too(busy, monkeypatch):
    monkeypatch.setattr(Request, "is_http2", True)
    assert ask(busy, HOST, "POST")[0].killed


AWAY_FROM_HERE = {"Sec-Fetch-Site": "cross-site"}


@pytest.mark.parametrize(
    "headers",
    [
        {},  # a page can leave out where it is, but not that it is another website
        {"Origin": "https://evil.example"},
        {"Origin": "null"},
        {"Origin": "http://localhost.evil.example"},
        {"Referer": "http://evil.example/http://localhost:4000/"},
        {"Origin": "https://evil.example", "Referer": "http://localhost:4000/"},
        # Chromium doesn't send `Sec-Fetch-Site` for a WebSocket, and an old browser never does.
        {"Sec-Fetch-Site": "", "Upgrade": "websocket", "Origin": "https://evil.example"},
        {"Sec-Fetch-Site": "", "Upgrade": "websocket", "Origin": "null"},  # from a closed-off frame
        {"Sec-Fetch-Site": "", "Referer": "https://evil.example/"},
        # Whatever the rest says: nothing on this page is ours.
        {"Sec-Fetch-Site": "same-origin", "Origin": "https://evil.example"},
        {"Sec-Fetch-Site": "none", "Origin": "null"},
        # A website can ask Chromium to open a page early, and that looks like a typed address.
        {"Sec-Fetch-Site": "none", "Sec-Purpose": "prefetch"},
        {"Sec-Fetch-Site": "none", "Sec-Purpose": "prefetch;prerender"},
    ],
)
def test_another_website_can_not_use_the_app(proxy, headers):
    # The browser of the user has our cookies, and any website that is open can send it here.
    headers = {name: value for name, value in {**AWAY_FROM_HERE, **headers}.items() if value}
    flow, recorded = ask(proxy, HOST, "POST", **headers)
    assert flow.response.status_code == 403
    assert recorded == []


@pytest.mark.parametrize(
    "headers",
    [
        {},  # an old browser, or a program such as curl
        {"Sec-Fetch-Site": "none"},  # someone typed the address
        {"Sec-Fetch-Site": "same-origin"},
        {"Sec-Fetch-Site": "same-site"},  # another part of the app: the port doesn't count
        # For a browser, these two names of this computer are two websites.
        {**AWAY_FROM_HERE, "Origin": "http://localhost:4000"},
        {**AWAY_FROM_HERE, "Referer": "http://[::1]:4000/notes"},
        {"Upgrade": "websocket", "Origin": "http://127.0.0.1:4000"},
        # An app with `Referrer-Policy: no-referrer` sends its own login form like this.
        {"Sec-Fetch-Site": "same-origin", "Origin": "null"},
        {"Sec-Fetch-Site": "same-origin", "Sec-Purpose": "prefetch"},
    ],
)
def test_the_pages_of_the_app_itself_still_work(proxy, headers):
    flow, recorded = ask(proxy, HOST, **headers)
    assert flow.response is None
    assert len(recorded) == 1


def test_the_automatic_browser_and_our_replays_can_come_from_another_website(proxy):
    assert ask(proxy, HOST, client=IN_THE_SANDBOX, **AWAY_FROM_HERE)[0].response is None
    assert ask(proxy, HOST, **REAL, **AWAY_FROM_HERE)[0].response is None


# --- Other ways to send a browser away --------------------------------------

AWAY = "http://192.0.2.9/live"


@pytest.mark.parametrize(
    "value",
    [
        *(f"0; url={AWAY}", f"0;URL='{AWAY}'", f'5 ; url = "{AWAY}"', f"0, {AWAY}", f"0 {AWAY}"),
        *(f"0;{AWAY}", "0; url=//192.0.2.9/live", "0; url=\\\\192.0.2.9", f"1.5;url={AWAY}"),
        "0; url=https://live.example.com/",
    ],
)
def test_a_refresh_can_not_lead_away_either(proxy, value):
    flow, _ = ask(proxy, HOST)
    response = answer(proxy, flow, 200, Refresh=value)
    assert response.status_code == 403
    assert "Refresh" not in response.headers
    assert b"blocked" in response.content
    # A replay doesn't follow it, and has to see the real answer.
    assert answer(proxy, ask(proxy, HOST, **REAL)[0], 200, Refresh=value).status_code == 200


@pytest.mark.parametrize(
    "value", ["30", "0; url=/login", "0;url=", f"0; url=http://{HOST}/a", "5; url=a?b=http://x.y/"]
)
def test_a_refresh_inside_the_app_works(proxy, value):
    response = answer(proxy, ask(proxy, HOST)[0], 200, Refresh=value)
    assert (response.status_code, response.headers["Refresh"]) == (200, value)


def test_a_refresh_of_an_app_with_https_stays_on_our_address(proxy):
    make_https(proxy)
    response = answer(proxy, ask(proxy, HOST)[0], 200, Refresh=f"0; url=https://{HOST}/a")
    assert response.headers["Refresh"] == f"0; url=http://{HOST}/a"


@pytest.mark.parametrize("status", [200, 201, 202, 300, 304, 400, 503])
def test_an_address_in_an_answer_that_is_not_a_redirect_is_not_blocked(proxy, status):
    # Many apps answer a saved form with 201 and their own public address. No browser goes there:
    # Chromium, Firefox and WebKit only follow `Location` with the codes in `REDIRECTS`.
    make_plain(proxy)
    flow, _ = ask(proxy, HOST)
    response = answer(proxy, flow, status, Location=AWAY)
    assert response.status_code == status and response.headers["Location"] == AWAY
    assert "X-Unlatched-Blocked" not in response.headers
    # They do follow this one, whatever the code is.
    flow, _ = ask(proxy, HOST)
    assert answer(proxy, flow, status, Refresh=f"0; url={AWAY}").status_code == 403


@pytest.mark.parametrize("status", [300, 301, 302, 304, 305, 399])
def test_curl_follows_more_redirects_and_those_are_blocked_too(proxy, status):
    # Our report has commands with `curl -L`.
    make_plain(proxy)
    curl = {"User-Agent": "curl/8.14.1"}
    assert answer(proxy, ask(proxy, HOST, **curl)[0], status, Location=AWAY).status_code == 403
    assert answer(proxy, ask(proxy, HOST, **curl)[0], status, Location="/a").status_code == status


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_every_redirect_that_a_browser_follows_is_still_blocked(proxy, status):
    make_plain(proxy)
    flow, _ = ask(proxy, HOST)
    assert answer(proxy, flow, status, Location=AWAY).status_code == 403


@pytest.mark.parametrize(
    ("policy", "left"),
    [
        ("upgrade-insecure-requests", ""),
        ("default-src 'self'; Upgrade-Insecure-Requests", "default-src 'self';"),
        ("upgrade-insecure-requests;script-src 'self'", ";script-src 'self'"),
        ("img-src *; upgrade-insecure-requests, frame-src a", "img-src *;, frame-src a"),
        ("default-src 'self'; report-uri /upgrade-insecure-requests", None),
        ("script-src 'nonce-1'", None),
    ],
)
def test_the_browser_is_not_sent_to_https_by_a_policy(proxy, policy, left):
    # Our address starts with http://, so a page with this can't load a part of itself.
    make_plain(proxy)
    flow, _ = ask(proxy, HOST)
    response = answer(proxy, flow, 200, **{"Content-Security-Policy": policy})
    assert response.headers["Content-Security-Policy"] == (policy if left is None else left)


def test_the_page_of_a_blocked_redirect_replaces_the_one_of_the_app(proxy):
    flow, _ = ask(proxy, HOST)
    cookies = {"Set-Cookie": "a=1", "Content-Encoding": "gzip", "Transfer-Encoding": "chunked"}
    response = answer(proxy, flow, 302, Location=AWAY, **cookies)
    page = response.content.decode()
    assert "192.0.2.9" in page
    assert response.headers["Content-Length"] == str(len(page.encode()))
    assert response.headers["X-Unlatched-Blocked"] == AWAY
    # The automatic browser may still be able to go on, and then it needs this.
    assert response.headers["Set-Cookie"] == "a=1"
    assert "Content-Encoding" not in response.headers
    assert "Transfer-Encoding" not in response.headers


@pytest.mark.parametrize("status", [302, 400], ids=["blocked", "switching to HTTPS"])
def test_a_page_without_an_end_is_never_kept(proxy, monkeypatch, status):
    spy_tls(monkeypatch, proxy, True)
    flow, _ = ask(proxy, HOST)
    flow.response = SimpleNamespace(
        status_code=status, headers=Headers({"Location": AWAY}), raw_content=None, stream=None
    )
    asyncio.run(proxy.responseheaders(flow))
    page = page_after(flow, b"from ", b"the app")
    assert page
    assert "the app" not in page.replace("the app in the sandbox", "")
    assert flow.response.headers["Content-Length"] == str(len(page.encode()))
    # Everything that comes later is dropped too.
    assert flow.response.stream(b"more") == b""
    proxy.response(flow)
    assert not hasattr(flow.response, "content")


def test_an_answer_to_head_has_no_page(proxy):
    flow, _ = ask(proxy, HOST, "HEAD")
    response = answer(proxy, flow, 302, Location=AWAY)
    assert response.status_code == 403
    assert not hasattr(response, "content")


# --- A recording that gets too large ----------------------------------------


def test_an_app_can_not_fill_the_disk_with_requests(proxy, monkeypatch):
    monkeypatch.setattr(addon, "MAX_RECORDING", 5000)
    file = Path(proxy.recording.name)
    ask(proxy, HOST)
    assert len(load_recording(file)) == 1
    for _ in range(100):
        ask(proxy, HOST, Cookie="x" * 100)
    ask(proxy, HOST, Cookie="x" * 10**6)
    assert file.stat().st_size < 5200
    # A part of it would look like a complete test.
    with pytest.raises(RecordingError, match="too many"):
        load_recording(file)


def recorded_lines(proxy):
    return [json.loads(line) for line in Path(proxy.recording.name).read_text().splitlines()]


def make_plain(proxy):
    proxy.schemes[proxy.upstream] = "http"


def make_https(proxy, host=HOST):
    """Switch the container behind `host` to HTTPS."""
    container = proxy.places.get(host.lower(), proxy.upstream)
    proxy.schemes[container] = "https"


def test_redirects_to_our_host_or_places_become_http_on_https_containers(proxy):
    make_https(proxy)
    flow, _ = ask(proxy, HOST)
    response = answer(proxy, flow, 302, Location=f"https://{HOST}/login?next=/a%20b")
    assert response.status_code == 302
    assert response.headers["Location"] == f"http://{HOST}/login?next=/a%20b"
    # Recorded after rewriting, so the recording shows http:// too.
    resp_line = [line for line in recorded_lines(proxy) if "response_headers" in line][-1]
    assert dict(resp_line["response_headers"])["Location"] == f"http://{HOST}/login?next=/a%20b"

    # A redirect between two parts in `places` is rewritten and allowed for the automatic browser.
    make_https(proxy, "localhost:8000")
    api_flow, _ = ask(proxy, "localhost:8000")
    api_resp = answer(proxy, api_flow, 302, Location="HTTPS://localhost:3000/login")
    assert api_resp.status_code == 302
    assert api_resp.headers["Location"] == "http://localhost:3000/login"


def test_redirects_outside_stay_blocked_on_https_containers(proxy):
    make_https(proxy)
    for target in (
        "https://live.example.com/login",
        f"https://{HOST}@live.example.com/",
        "https://127.0.0.1:8080/login",
    ):
        flow, _ = ask(proxy, HOST)
        response = answer(proxy, flow, 302, Location=target)
        assert response.status_code == 403
        assert response.headers["X-Unlatched-Blocked"] == target
    # On our own address (not in `places`), a redirect to a place is still blocked.
    flow, _ = ask(proxy, HOST)
    response = answer(proxy, flow, 302, Location="https://localhost:3000/login")
    assert response.status_code == 403
    assert response.headers["X-Unlatched-Blocked"] == "http://localhost:3000/login"


def test_cors_allow_origin_becomes_http_for_our_hosts_on_https_containers(proxy):
    make_https(proxy, "localhost:8000")
    flow, _ = ask(proxy, "localhost:8000")
    resp = answer(proxy, flow, 200, **{"Access-Control-Allow-Origin": "https://localhost:3000"})
    assert resp.headers["Access-Control-Allow-Origin"] == "http://localhost:3000"
    resp_line = [line for line in recorded_lines(proxy) if "response_headers" in line][-1]
    assert dict(resp_line["response_headers"])["Access-Control-Allow-Origin"] == (
        "http://localhost:3000"
    )

    make_https(proxy)
    own_flow, _ = ask(proxy, HOST)
    own_resp = answer(proxy, own_flow, 200, **{"Access-Control-Allow-Origin": f"https://{HOST}"})
    assert own_resp.headers["Access-Control-Allow-Origin"] == f"http://{HOST}"

    # Other origins and wildcards stay untouched.
    for value in ("https://other.example.com", "*"):
        other, _ = ask(proxy, "localhost:8000")
        other_resp = answer(proxy, other, 200, **{"Access-Control-Allow-Origin": value})
        assert other_resp.headers["Access-Control-Allow-Origin"] == value

    # Plain HTTP containers stay untouched.
    proxy.schemes[("web", 80)] = "http"
    plain, _ = ask(proxy, HOST)
    plain_resp = answer(
        proxy, plain, 200, **{"Access-Control-Allow-Origin": "https://localhost:3000"}
    )
    assert plain_resp.headers["Access-Control-Allow-Origin"] == "https://localhost:3000"


def test_redirects_are_not_rewritten_on_plain_containers(proxy):
    proxy.schemes[("web", 80)] = "http"
    flow, _ = ask(proxy, HOST)
    response = answer(proxy, flow, 302, Location=f"https://{HOST}/login")
    assert response.status_code == 302
    assert response.headers["Location"] == f"https://{HOST}/login"


def test_origin_and_referer_become_https_for_the_app_but_stay_http_in_recording(proxy):
    make_https(proxy)
    flow, _ = ask(
        proxy,
        HOST,
        method="POST",
        Origin=f"http://{HOST}",
        Referer=f"http://{HOST}/login?a=1",
    )
    assert flow.request.headers["Origin"] == f"https://{HOST}"
    assert flow.request.headers["Referer"] == f"https://{HOST}/login?a=1"
    # The recording keeps what the browser really sent.
    req_headers = dict(recorded_lines(proxy)[-1]["request_headers"])
    assert req_headers["Origin"] == f"http://{HOST}"
    assert req_headers["Referer"] == f"http://{HOST}/login?a=1"


def test_foreign_origin_and_referer_and_plain_containers_are_not_rewritten(proxy):
    make_https(proxy)
    flow, _ = ask(
        proxy,
        HOST,
        Origin="http://other.example.com",
        Referer=f"http://{HOST}@evil.example.com/page",
    )
    assert flow.request.headers["Origin"] == "http://other.example.com"
    assert flow.request.headers["Referer"] == f"http://{HOST}@evil.example.com/page"

    # Plain HTTP container leaves Origin and Referer untouched.
    proxy.schemes[("web", 80)] = "http"
    plain, _ = ask(proxy, HOST, Origin=f"http://{HOST}", Referer=f"http://{HOST}/form")
    assert plain.request.headers["Origin"] == f"http://{HOST}"
    assert plain.request.headers["Referer"] == f"http://{HOST}/form"


def test_origin_from_another_part_only_becomes_https_if_that_part_is_https(proxy):
    make_https(proxy, "localhost:8000")
    proxy.schemes[("web", 80)] = "http"
    flow, _ = ask(proxy, "localhost:8000", Origin="http://localhost:3000")
    assert flow.request.headers["Origin"] == "http://localhost:3000"

    proxy.schemes[("web", 80)] = "https"
    flow2, _ = ask(proxy, "localhost:8000", Origin="http://localhost:3000")
    assert flow2.request.headers["Origin"] == "https://localhost:3000"


def test_https_header_is_only_sent_on_replays_and_stripped_from_app_answers(proxy):
    make_https(proxy)
    # Replay to HTTPS container gets X-Unlatched-Https: 1.
    replay_flow, _ = ask(proxy, HOST, **REAL)
    replay_resp = answer(proxy, replay_flow, 200)
    assert replay_resp.headers["X-Unlatched-Https"] == "1"

    # Browser request to HTTPS container does not get it, even if the app sends it itself.
    browser_flow, _ = ask(proxy, HOST)
    browser_resp = answer(proxy, browser_flow, 200, **{"X-Unlatched-Https": "1"})
    assert "X-Unlatched-Https" not in browser_resp.headers
    resp_line = [line for line in recorded_lines(proxy) if "response_headers" in line][-1]
    assert "X-Unlatched-Https" not in dict(resp_line["response_headers"])

    # Plain HTTP container never gets it, even on replay when the app tries to spoof it.
    proxy.schemes[("web", 80)] = "http"
    plain_replay, _ = ask(proxy, HOST, **REAL)
    plain_resp = answer(proxy, plain_replay, 200, **{"x-unlatched-https": "1"})
    assert "X-Unlatched-Https" not in plain_resp.headers


def test_websocket_upgrades_work_on_https_containers(proxy):
    make_https(proxy)
    flow, _ = ask(
        proxy,
        HOST,
        path="/ws",
        Origin=f"http://{HOST}",
        Upgrade="websocket",
        Connection="Upgrade",
    )
    assert flow.request.scheme == "https"
    assert flow.request.headers["Origin"] == f"https://{HOST}"
    resp = answer(proxy, flow, 101, Upgrade="websocket", Connection="Upgrade")
    assert resp.status_code == 101
    assert resp.stream is None


def test_the_addon_turns_off_upstream_certificate_checks_in_mitmproxy(proxy, monkeypatch):
    fake = ModuleType("mitmproxy")
    fake.ctx = SimpleNamespace(options=SimpleNamespace(ssl_insecure=False))
    monkeypatch.setitem(sys.modules, "mitmproxy", fake)
    proxy.running()
    assert fake.ctx.options.ssl_insecure is True


# --- Canary -----------------------------------------------------------------

CANARY = "unlatched-0a1b2c3d"


@pytest.mark.parametrize(
    "chunks",
    [
        [b"a unlatched-0a1b2c3d b"],
        [b"a unlatched-0a", b"1b2c3d b"],
        [bytes([byte]) for byte in b"xx unlatched-0a1b2c3d"],
    ],
)
def test_the_canary_is_found_across_chunks(chunks):
    scanner = Scanner(CANARY)
    assert sum(scanner.found_in(chunk) for chunk in chunks) == 1
    assert scanner.size == sum(map(len, chunks))


def test_the_canary_is_reported_once():
    scanner = Scanner(CANARY)
    assert [scanner.found_in(CANARY.encode()) for _ in range(2)] == [True, False]


def test_a_part_of_the_canary_is_not_enough():
    scanner = Scanner(CANARY)
    assert not any(scanner.found_in(c) for c in (b"unlatched-", b"x", b"0a1b2c3d", b""))


def test_the_canary_image_is_a_valid_png_with_the_text_inside():
    data = canary_png(CANARY)
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert CANARY.encode() in data
    # Walk through the parts the way an image reader does, and check each checksum.
    position, parts = 8, {}
    while position < len(data):
        length = int.from_bytes(data[position : position + 4])
        kind = data[position + 4 : position + 8]
        body = data[position + 8 : position + 8 + length]
        assert int.from_bytes(data[position + 8 + length :][:4]) == zlib.crc32(kind + body)
        parts[kind] = body
        position += length + 12
    width, height = int.from_bytes(parts[b"IHDR"][:4]), int.from_bytes(parts[b"IHDR"][4:8])
    # Every row has one byte for the filter and three per pixel.
    assert len(zlib.decompress(parts[b"IDAT"])) == height * (1 + 3 * width)
    assert list(parts)[-1] == b"IEND"
