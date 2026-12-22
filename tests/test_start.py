"""Start a real app and try to get out of the sandbox."""

import json
import socket
import subprocess
from contextlib import contextmanager
from pathlib import Path

import httpx
import pytest
from conftest import docker

from unlatched import sandbox
from unlatched.compose import LABEL, Change, add_proxy, build_sandbox
from unlatched.sandbox import SandboxError

pytestmark = pytest.mark.docker
TINY = Path(__file__).parent / "apps" / "tiny" / "docker-compose.yml"


def start(run_id, compose_file=TINY, entry=("web", 8000), timeout=60):
    folder = sandbox.create_run_dir(run_id)
    parsed = sandbox.parse_compose(compose_file)
    built = build_sandbox(
        parsed.project, compose_dir=compose_file.parent, run_id=run_id, run_dir=folder
    )
    port = sandbox.free_port()
    compose = add_proxy(built.compose, run_id=run_id, addon=sandbox.ADDON, entry=entry, port=port)
    sandbox.pull_images([s["image"] for s in compose["services"].values()])
    sandbox.start(run_id, compose, built.copies)
    url = f"http://127.0.0.1:{port}"
    sandbox.wait_until_ready(run_id, url, entry[0], timeout=timeout)
    return url


@pytest.fixture(scope="module")
def tiny(tmp_path_factory):
    """One running app for all tests that only look at it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("XDG_STATE_HOME", str(tmp_path_factory.mktemp("state")))
        run_id = sandbox.new_run_id()
        try:
            yield run_id, start(run_id)
        finally:
            sandbox.cleanup(run_id)


def container(run_id, service):
    return docker(
        *("ps", "-q", "--filter", f"label={LABEL}={run_id}"),
        *("--filter", f"label=com.docker.compose.service={service}"),
    )


def python_in(container_id, code, *args):
    """Run Python inside a container and return the last line it prints."""
    result = subprocess.run(
        ["docker", "exec", container_id, "python3", "-c", code, *args],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return (result.stdout + result.stderr).strip().splitlines()[-1]


CONNECT = """
import socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=3)
    print("connected")
except OSError as error:
    print("blocked:", error)
"""


@contextmanager
def host_service(address):
    """A service on the host that listens on one address."""
    with socket.create_server((address, 0)) as server:
        yield server.getsockname()[1]


# --- The app works ----------------------------------------------------------


def test_the_app_answers_on_the_printed_address(tiny):
    _, url = tiny
    assert httpx.get(url).text == "hello from tiny"


def test_containers_find_each_other_by_their_old_names(tiny):
    _, url = tiny
    assert httpx.get(f"{url}/cache").text == "cache says 200"


def test_the_app_sees_the_address_the_browser_uses(tiny):
    _, url = tiny
    headers = httpx.get(f"{url}/headers", headers={"X-Unlatched-Replay": "1"}).json()
    assert headers["Host"] == url.removeprefix("http://")
    assert "x-unlatched-replay" not in {name.lower() for name in headers}


def test_the_address_is_only_open_on_this_machine(tiny):
    run_id, _ = tiny
    ports = json.loads(
        docker(
            "inspect", "-f", "{{json .NetworkSettings.Ports}}", container(run_id, "unlatched-proxy")
        )
    )
    assert [p["HostIp"] for p in ports["8080/tcp"]] == ["127.0.0.1"]
    assert "8000/tcp" not in json.loads(
        docker("inspect", "-f", "{{json .HostConfig.PortBindings}}", container(run_id, "web"))
    )


# --- Redirects --------------------------------------------------------------


def test_a_redirect_to_another_host_is_blocked_and_explained(tiny):
    _, url = tiny
    response = httpx.get(f"{url}/elsewhere")
    assert "location" not in response.headers
    assert "live.example.com" in response.text
    assert "unlatched" in response.text


def test_a_redirect_inside_the_app_works(tiny):
    _, url = tiny
    assert httpx.get(f"{url}/inside").headers["location"] == "/"


def test_a_replay_sees_the_original_redirect(tiny):
    # Replays don't follow redirects, and the checks need to know that the app sent one.
    _, url = tiny
    response = httpx.get(f"{url}/elsewhere", headers={"X-Unlatched-Replay": "1"})
    assert response.status_code == 302


# --- The app can't get out --------------------------------------------------


@pytest.mark.parametrize("service", ["web", "cache"])
def test_the_app_can_not_reach_the_internet_or_dns(tiny, service):
    app = container(tiny[0], service)
    assert python_in(app, CONNECT, "1.1.1.1", "443").startswith("blocked")
    assert python_in(app, CONNECT, "1.1.1.1", "53").startswith("blocked")
    lookup = "import socket; print('found', socket.gethostbyname('example.com'))"
    assert "found" not in python_in(app, lookup)


def test_the_app_can_not_reach_a_service_on_the_host(tiny):
    app = container(tiny[0], "web")
    bridge = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    with host_service(bridge) as port:
        # First prove that this test can fail: on a normal network the service is reachable.
        normal = docker(
            *("run", "--rm", "python:3-alpine", "python3", "-c", CONNECT, bridge, str(port))
        )
        assert normal == "connected"
        assert python_in(app, CONNECT, bridge, str(port)).startswith("blocked")


def test_no_address_in_the_apps_own_network_is_the_host(tiny):
    # With `internal` alone, the host answers on the first address of the network.
    run_id, _ = tiny
    network = docker(
        *("network", "ls", "-q", "--no-trunc", "--filter", f"label={LABEL}={run_id}"),
        *("--filter", "name=_app"),
    )
    addresses = sandbox._host_addresses(sandbox.bridge_name(network))
    assert sandbox.reachable_addresses(addresses) == []


def test_the_app_can_not_send_raw_packets(tiny):
    code = "import socket; socket.socket(socket.AF_PACKET, socket.SOCK_RAW); print('open')"
    for service in ("web", "cache"):
        assert "PermissionError" in python_in(container(tiny[0], service), code)


PROXY_REQUEST = """
import socket, sys
s = socket.create_connection(("unlatched-proxy", 8080), timeout=5)
s.sendall(sys.argv[1].encode().decode("unicode_escape").encode())
data = b""
try:
    while chunk := s.recv(4096):
        data += chunk
except OSError:
    pass
print(repr(data))
"""


@pytest.mark.parametrize(
    "request_text",
    [
        r"GET http://{target}/ HTTP/1.1\r\nHost: {target}\r\nConnection: close\r\n\r\n",
        r"GET / HTTP/1.1\r\nHost: {target}\r\nConnection: close\r\n\r\n",
        r"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\nGET / HTTP/1.1\r\n\r\n",
    ],
    ids=["absolute url", "host header", "connect"],
)
def test_the_app_can_not_use_our_proxy_as_a_way_out(tiny, request_text):
    app = container(tiny[0], "web")
    bridge = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    with socket.create_server((bridge, 0)) as server:
        target = f"{bridge}:{server.getsockname()[1]}"
        answer = python_in(app, PROXY_REQUEST, request_text.replace("{target}", target))
        # The kernel queues connections, so one made during the request is still waiting here.
        server.settimeout(0.5)
        with pytest.raises(TimeoutError):
            server.accept()
    assert answer.startswith("b'"), answer


# --- Files and real data ----------------------------------------------------


def test_nothing_in_the_sandbox_is_mounted_from_the_users_folder(tiny):
    run_id, _ = tiny
    for service in ("web", "cache"):
        mounts = json.loads(docker("inspect", "-f", "{{json .Mounts}}", container(run_id, service)))
        for mount in mounts:
            assert not mount["Source"].startswith(str(TINY.parent))


# --- Apps that don't start --------------------------------------------------


def broken(tmp_path, code):
    path = tmp_path / "docker-compose.yml"
    command = json.dumps(["python3", "-c", code])
    path.write_text(f"services: {{web: {{image: 'python:3-alpine', command: {command}}}}}")
    return path


def test_an_app_that_stops_is_reported_with_its_logs(run_id, tmp_path):
    path = broken(tmp_path, "raise SystemExit('no such setting')")
    with pytest.raises(SandboxError, match="stopped"):
        start(run_id, path)
    assert "no such setting" in sandbox.app_logs(run_id)


def test_an_app_that_never_answers_is_reported(run_id, tmp_path):
    path = broken(tmp_path, "import time; time.sleep(60)")
    with pytest.raises(SandboxError, match="did not answer"):
        start(run_id, path, timeout=3)


CHANGES = [
    Change("web", "restart", "removed"),
    Change("web", "secrets", "removed"),
    Change("web", "cap_add", "removed", host_power=True),
    Change("web", "volumes", "/x is not mounted", warning=True),
    Change("web", "env_file", "not read", warning=True),
]


@pytest.mark.parametrize(
    ("logs", "key"),
    [
        ("chown: Operation not permitted", "cap_add"),
        ("cat: /run/secrets/db: No such file or directory", "secrets"),
        ("open /etc/app.conf: no such file", "volumes"),
        ("DB_PASS is not set", "env_file"),
        ("something else", "cap_add"),
    ],
)
def test_the_likely_cause_is_named(logs, key):
    assert sandbox.likely_cause(logs, CHANGES).key == key


def test_no_cause_is_invented():
    assert sandbox.likely_cause("Operation not permitted", CHANGES[:1]) is None


def test_app_logs_can_not_control_the_terminal(run_id, tmp_path):
    code = "print('\\x1b]0;title\\x07 \\x1b[31mred \\x9b2J caf\\xe9'); raise SystemExit(1)"
    with pytest.raises(SandboxError):
        start(run_id, broken(tmp_path, code))
    logs = sandbox.app_logs(run_id)
    assert "red" in logs
    assert "café" in logs
    assert not set(logs) & {"\x1b", "\x07", "\x9b"}
