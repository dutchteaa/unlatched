"""The redirect rule. The rest of the addon is tested inside the real proxy in test_start.py."""

import asyncio
import json
import socket
import sys
import zlib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from unlatched.addon import Scanner, Unlatched, canary_png, leads_away

HOST = "127.0.0.1:4000"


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

    def __setattr__(self, name, value):
        super().__setattr__(name, value)
        if name == "host" and "headers" in vars(self):
            self.headers["Host"] = value


def ask(proxy, host, method="GET", path="/notes?a=1", **headers):
    request = Request(
        scheme="http", host="web", port=80, method=method, path=path, timestamp_start=1.0
    )
    request.headers = Headers({"Host": host, **headers})
    request.get_content = lambda strict: b""
    flow = SimpleNamespace(id=host, metadata={}, request=request, response=None)
    asyncio.run(proxy.requestheaders(flow))
    proxy.request(flow)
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

    def items(self, multi=False):
        return super().items()


@pytest.mark.parametrize("host", ["127.0.0.1:4000", "localhost:3000", "live.example.com", ""])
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


def test_without_the_network_of_the_app_there_is_no_proxy(proxy, monkeypatch):
    monkeypatch.delenv("UNLATCHED_NETWORK")
    with pytest.raises(KeyError):
        Unlatched()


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


def recorded_lines(proxy):
    return [json.loads(line) for line in Path(proxy.recording.name).read_text().splitlines()]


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
    replay_flow, _ = ask(proxy, HOST, **{"X-Unlatched-Replay": "1"})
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
    plain_replay, _ = ask(proxy, HOST, **{"X-Unlatched-Replay": "1"})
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
