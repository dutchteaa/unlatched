"""The redirect rule. The rest of the addon is tested inside the real proxy in test_start.py."""

import asyncio
import json
import socket
import zlib
from pathlib import Path
from types import SimpleNamespace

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


def ask(proxy, host, method="GET", **headers):
    request = Request(host="web", port=80, method=method, path="/notes?a=1", timestamp_start=1.0)
    request.headers = Headers({"Host": host, **headers})
    request.get_content = lambda strict: b""
    flow = SimpleNamespace(id=host, metadata={}, request=request)
    asyncio.run(proxy.requestheaders(flow))
    proxy.request(flow)
    lines = Path(proxy.recording.name).read_text().splitlines()
    return flow, [json.loads(line)["path"] for line in lines]


class Headers(dict):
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
