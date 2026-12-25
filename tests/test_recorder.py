"""What the real proxy records, and what it leaves alone."""

import base64
import os
import socket
import time

import httpx
import pytest
from conftest import CANARY, container, docker

from unlatched import sandbox
from unlatched.addon import request_value
from unlatched.record import load_recording

pytestmark = pytest.mark.docker


def recorded(run_id, path):
    """The last recorded request for a path. The proxy can need a moment to finish writing."""
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        found = [e for e in load_recording(sandbox.recording_file(run_id)) if e.path == path]
        if found and found[-1].size is not None:
            break
        time.sleep(0.05)
    return found[-1] if found else None


def test_a_request_is_recorded_with_its_credentials(tiny):
    run_id, url = tiny
    before = time.time()
    httpx.get(f"{url}/notes?a=1&a=%20", headers={"Cookie": "x=y"})
    exchange = recorded(run_id, "/notes?a=1&a=%20")
    assert exchange.method == "GET"
    assert exchange.status == 200
    assert exchange.size == len("hello from tiny")
    assert ("Cookie", "x=y") in exchange.request_headers
    assert ("Content-Length", "15") in exchange.response_headers
    # Phases are split on the clock of the host, so both clocks must agree.
    assert before <= exchange.started <= time.time()


def test_passwords_and_pages_are_not_recorded(tiny):
    run_id, url = tiny
    page_text = "Any name and password works"
    assert page_text in httpx.get(f"{url}/login").text
    httpx.post(f"{url}/login", content="password=hunter2hunter2")
    assert recorded(run_id, "/login").method == "POST"
    text = sandbox.recording_file(run_id).read_text()
    assert "hunter2" not in text
    assert page_text not in text


def test_startup_and_replays_are_not_recorded(tiny):
    run_id, url = tiny
    httpx.get(
        f"{url}/replayed", headers={"X-Unlatched-Replay": request_value(sandbox.secret(run_id))}
    )
    httpx.get(f"{url}/marker")
    assert recorded(run_id, "/marker")
    paths = [e.path for e in load_recording(sandbox.recording_file(run_id))]
    assert "/replayed" not in paths
    assert "/" not in paths  # what we asked for while waiting for the app


def test_the_recording_is_private(tiny):
    run_id, url = tiny
    httpx.get(f"{url}/private")
    recorded(run_id, "/private")
    file = sandbox.recording_file(run_id)
    assert file.stat().st_uid == os.getuid()
    assert file.parent.stat().st_mode & 0o777 == 0o700
    proxy = container(run_id, "unlatched-proxy")
    # Addresses can hold a token, so they don't belong in the proxy's log either.
    assert "/private" not in docker("logs", proxy)


def test_the_original_redirect_is_recorded(tiny):
    run_id, url = tiny
    assert httpx.get(f"{url}/elsewhere").status_code == 403
    exchange = recorded(run_id, "/elsewhere")
    assert exchange.status == 302
    assert exchange.size == 0
    assert ("Location", "https://live.example.com/login") in exchange.response_headers


def test_the_canary_is_noticed_in_both_directions(tiny):
    run_id, url = tiny
    httpx.post(f"{url}/note", content=f"title={CANARY}")
    httpx.get(f"{url}/notes", headers={"Cookie": "session=letmein"})
    sent, received = recorded(run_id, "/note"), recorded(run_id, "/notes")
    assert (sent.canary_sent, sent.canary_received) == (True, False)
    assert (received.canary_sent, received.canary_received) == (False, True)


def test_an_upload_can_be_larger_than_the_memory_of_our_proxy(run_id):
    from conftest import start

    url, proxy = start(run_id), container(run_id, "unlatched-proxy")
    docker("update", "--memory", "256m", "--memory-swap", "256m", proxy)
    mb = 1024 * 1024
    parts = (b"x" * mb if number else CANARY.encode().ljust(mb) for number in reversed(range(400)))
    length = {"Content-Length": str(400 * mb)}
    answer = httpx.post(f"{url}/logout", content=parts, headers=length, timeout=60)
    assert answer.status_code == 303
    assert recorded(run_id, "/logout").canary_sent
    assert sandbox.proxy_runs(run_id)


def test_live_updates_are_not_held_back(tiny):
    run_id, url = tiny
    httpx.post(f"{url}/note", content=CANARY)
    started = time.monotonic()
    with httpx.stream("GET", f"{url}/events") as response:
        chunks = response.iter_raw()
        assert b"first" in next(chunks)
        assert time.monotonic() - started < 2
        # It is already recorded, although it is not finished.
        [exchange] = [
            e for e in load_recording(sandbox.recording_file(run_id)) if e.path == "/events"
        ]
        assert exchange.status == 200
        assert CANARY.encode() in b"".join(chunks)
    assert recorded(run_id, "/events").canary_received


def test_websockets_keep_working(tiny):
    run_id, url = tiny
    key = base64.b64encode(b"0123456789abcdef").decode()
    with socket.create_connection(("127.0.0.1", int(url.rpartition(":")[2])), timeout=5) as client:
        client.sendall(
            f"GET /ws HTTP/1.1\r\nHost: {url[7:]}\r\nUpgrade: websocket\r\n"
            f"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
            f"Sec-WebSocket-Key: {key}\r\n\r\n".encode()
        )
        reader = client.makefile("rb")
        assert b"101" in reader.readline()
        while reader.readline() != b"\r\n":
            pass
        client.sendall(b"\x81\x82" + b"\0\0\0\0" + b"hi")
        assert reader.read(4) == b"\x81\x02hi"
    [exchange] = [e for e in load_recording(sandbox.recording_file(run_id)) if e.path == "/ws"]
    assert exchange.why_skipped == "live connection (WebSocket)"


@pytest.mark.parametrize(("kind", "mime"), [("txt", "text/plain"), ("png", "image/png")])
def test_canary_files_are_served_and_named_after_the_canary(tiny, kind, mime):
    run_id, url = tiny
    response = httpx.get(f"{url}/__unlatched__/canary.{kind}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(mime)
    assert f'filename="{CANARY}.{kind}"' in response.headers["content-disposition"]
    assert CANARY.encode() in response.content


def test_our_own_addresses_never_reach_the_app_or_the_recording(tiny):
    run_id, url = tiny
    assert httpx.get(f"{url}/__unlatched__/other").status_code == 404
    httpx.get(f"{url}/marker2")
    assert recorded(run_id, "/marker2")
    assert "__unlatched__" not in sandbox.recording_file(run_id).read_text()


# Like the page of the app would ask for it, but from its container.
FROM_THE_APP = """
import http.client
for host in ("unlatched-proxy", "127.0.0.1"):
    page = http.client.HTTPConnection(host, 8080 if host == "unlatched-proxy" else 8000, timeout=5)
    try:
        page.request("GET", "/from-the-app", headers={"Host": "127.0.0.1"})
        print(host, page.getresponse().status, end=" ")
    except OSError:
        print(host, "nothing", end=" ")
"""


def test_the_app_can_not_write_in_our_recording(tiny):
    # Otherwise it could ask for its private pages before the login, and then they count as public.
    run_id, url = tiny
    app = container(run_id, "web")
    # The app does answer on this address, only not through our proxy.
    assert docker("exec", app, "python3", "-c", FROM_THE_APP) == (
        "unlatched-proxy nothing 127.0.0.1 200"
    )
    httpx.get(f"{url}/marker3")
    assert recorded(run_id, "/marker3")
    assert recorded(run_id, "/from-the-app") is None


def test_a_proxy_that_can_not_record_is_an_error(run_id, monkeypatch):
    # Without this, a run would look fine and find nothing.
    from conftest import start

    real = sandbox.create_run_dir

    def read_only(run_id):
        folder = real(run_id)
        sandbox.recording_file(run_id).parent.chmod(0o500)
        return folder

    monkeypatch.setattr(sandbox, "create_run_dir", read_only)
    with pytest.raises(sandbox.SandboxError, match="unlatched-proxy.*stopped"):
        start(run_id, timeout=20)
