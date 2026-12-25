"""Start an app that only speaks HTTPS and reach it through the proxy."""

import shutil
from contextlib import suppress
from pathlib import Path

import httpx
import pytest
from conftest import container, docker, eventually, start
from test_start import another_container, python_in

from unlatched import sandbox
from unlatched.addon import request_value
from unlatched.sandbox import SandboxError

SEALED = Path(__file__).parent / "apps" / "sealed" / "docker-compose.yml"

pytestmark = pytest.mark.docker


def test_an_https_only_app_answers_through_the_proxy(run_id):
    url = start(run_id, SEALED, entry=("web", 8443))

    page = httpx.get(url)
    assert page.status_code == 200
    assert "hello from sealed" in page.text
    assert "x-unlatched-https" not in page.headers

    replay = httpx.get(url, headers={"X-Unlatched-Replay": request_value(sandbox.secret(run_id))})
    assert replay.status_code == 200
    assert replay.headers.get("x-unlatched-https") == "1"

    inside = httpx.get(f"{url}/inside")
    assert inside.status_code == 302
    assert inside.headers["location"] == f"{url}/login"

    elsewhere = httpx.get(f"{url}/elsewhere")
    assert elsewhere.status_code == 403
    assert "location" not in elsewhere.headers

    seen = httpx.get(f"{url}/headers", headers={"Origin": url, "Referer": f"{url}/form"}).json()
    headers = {name.lower(): value for name, value in seen.items()}
    https_url = "https://" + url.removeprefix("http://")
    assert headers["host"] == url.removeprefix("http://")
    assert headers["origin"] == https_url
    assert headers["referer"] == f"{https_url}/form"


def test_the_app_sees_the_name_of_its_container(run_id):
    # It can choose its certificate or its page by that name, so it must not be an address.
    url = start(run_id, SEALED, entry=("web", 8443))
    assert httpx.get(f"{url}/name").text == "web"


def test_an_https_app_that_starts_again_on_another_address_still_works(run_id):
    url = start(run_id, SEALED, entry=("web", 8443))
    app = container(run_id, "web")
    address = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
    before = docker("inspect", "-f", address, app)
    docker("stop", "--time", "1", app)
    another_container(run_id, "app", "python:3-alpine", "sleep", "60")
    assert httpx.get(url).status_code == 502
    docker("start", app)
    assert docker("inspect", "-f", address, app) != before
    assert eventually(lambda: httpx.get(url).status_code == 200, timeout=15)


# Speaks HTTPS, and writes down every connection before the handshake.
LIVE = """
import socket, ssl
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/app/test-only-cert.pem", "/app/test-only-key.pem")
server = socket.create_server(("", 8443))
while True:
    client, _ = server.accept()
    print("somebody connected", flush=True)
    try:
        client = context.wrap_socket(client, server_side=True)
        client.recv(9999)
        client.sendall(b"HTTP/1.1 200 OK\\r\\nContent-Length: 4\\r\\n\\r\\nLIVE")
    except OSError:
        pass
    client.close()
"""

HANDSHAKE = """
import socket, ssl
context = ssl._create_unverified_context()
try:
    context.wrap_socket(socket.create_connection(("web", 8443), timeout=3))
    print("connected")
except OSError as error:
    print("blocked:", error)
"""


def answers(url):
    with suppress(httpx.TransportError):
        return httpx.get(url, timeout=20).status_code


@pytest.mark.parametrize("seconds", [6, 0])
def test_the_proxy_never_goes_on_with_another_https_app(run_id, tmp_path, seconds):
    """With 0 seconds, the proxy doesn't know yet if the app speaks HTTPS, so it wants to try."""
    folder = tmp_path / "app"
    shutil.copytree(SEALED.parent, folder)
    path = folder / "docker-compose.yml"
    command = '["python3", "-u", "/app/server.py"]'
    stops = f'["sh", "-c", "[ {seconds} = 0 ] || timeout {seconds} python3 /app/server.py; exit 1"]'
    assert command in path.read_text()
    path.write_text(path.read_text().replace(command, stops))
    if seconds:
        start(run_id, path, entry=("web", 8443))
        app = container(run_id, "web")
        eventually(lambda: docker("inspect", "-f", "{{.State.Status}}", app) == "exited")
    else:
        with pytest.raises(SandboxError, match="stopped"):
            start(run_id, path, entry=("web", 8443))
    proxy = container(run_id, "unlatched-proxy")
    url = "http://" + docker("port", proxy, "8080/tcp")
    # The app can stop before the proxy listens. Without this, the test would prove nothing.
    eventually(lambda: answers(url) == 502)
    live = another_container(
        *(run_id, "outside", "--network-alias", "web", "--volume", f"{SEALED.parent}:/app:ro"),
        *("python:3-alpine", "python3", "-c", LIVE),
    )

    def connections():
        return sandbox.container_log(live, lines=99).count("somebody connected")

    # First prove that this test can fail: a normal program in the proxy gets through.
    eventually(lambda: python_in(proxy, HANDSHAKE) == "connected")
    before = connections()
    assert before
    for method in ("GET", "POST"):
        for _ in range(3):
            assert httpx.request(method, url, timeout=20).status_code == 502
    # Not even a handshake.
    assert connections() == before
