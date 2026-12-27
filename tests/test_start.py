"""Start a real app and try to get out of the sandbox."""

import json
import re
import socket
import subprocess
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from conftest import TINY, container, docker, eventually, start

from unlatched import sandbox
from unlatched.addon import request_value
from unlatched.compose import LABEL, Change
from unlatched.record import load_lookups
from unlatched.sandbox import SandboxError

pytestmark = pytest.mark.docker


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
    assert "hello from tiny" in httpx.get(url).text


def test_containers_find_each_other_by_their_old_names(tiny):
    _, url = tiny
    assert httpx.get(f"{url}/cache").text == "cache says 200"


def test_the_app_sees_the_address_the_browser_uses(tiny):
    run_id, url = tiny
    ours = {"X-Unlatched-Replay": request_value(sandbox.secret(run_id))}
    headers = httpx.get(f"{url}/headers", headers=ours).json()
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
    run_id, url = tiny
    ours = {"X-Unlatched-Replay": request_value(sandbox.secret(run_id))}
    response = httpx.get(f"{url}/elsewhere", headers=ours)
    assert response.status_code == 302
    assert response.headers["X-Unlatched-Answer"] == sandbox.secret(run_id)


# --- The app can't get out --------------------------------------------------


@pytest.mark.parametrize("service", ["web", "cache"])
def test_the_app_can_not_reach_the_internet_or_dns(tiny, service):
    app = container(tiny[0], service)
    assert python_in(app, CONNECT, "1.1.1.1", "443").startswith("blocked")
    assert python_in(app, CONNECT, "1.1.1.1", "53").startswith("blocked")
    lookup = "import socket; print('found', socket.gethostbyname('example.com'))"
    assert "found" not in python_in(app, lookup)


def test_the_names_that_the_app_looks_up_are_written_down(tiny):
    run_id, url = tiny
    # Our own names still work, and are not in the list. The cache is asked for by its old name.
    assert httpx.get(f"{url}/cache").text == "cache says 200"
    lookup = "import socket; print('found', socket.gethostbyname('late.example.com'))"
    assert "found" not in python_in(container(run_id, "cache"), lookup)
    own_names = {"web", "cache", "tiny_web", "tiny_cache"}
    found = load_lookups(sandbox.lookups_file(run_id), run_id, own_names)
    # The first one was at the start of the app, before anyone opened it.
    assert found["web"] == ["updates.example.com"]
    assert "late.example.com" in found["cache"]


def test_the_dns_server_can_not_reach_the_internet_or_the_host(tiny):
    dns = container(tiny[0], "unlatched-dns")
    assert python_in(dns, CONNECT, "1.1.1.1", "443").startswith("blocked")
    assert python_in(dns, CONNECT, "1.1.1.1", "53").startswith("blocked")
    bridge = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    with host_service(bridge) as port:
        assert python_in(dns, CONNECT, bridge, str(port)).startswith("blocked")


def test_the_proxy_gets_no_answer_from_the_internet(tiny):
    # It is also on a normal network, for its port. An app that breaks into it is not outside yet.
    run_id, url = tiny
    proxy = container(run_id, "unlatched-proxy")
    # First prove that this test can fail: a normal container does get an answer.
    normal = ("run", "--rm", "python:3-alpine", "python3", "-c", CONNECT)
    for address, port in (("1.1.1.1", "443"), ("8.8.8.8", "53")):
        assert docker(*normal, address, port) == "connected"
        assert python_in(proxy, CONNECT, address, port).startswith("blocked")
    assert "hello from tiny" in httpx.get(url).text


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


# A program that chooses the network card itself doesn't need a route to the host.
SEND = """
import socket, sys
for address in sys.argv[2:]:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"eth0")
    s.sendto(address.encode(), (address, int(sys.argv[1])))
print("sent")
"""


def test_the_app_can_not_send_packets_to_the_host(tiny):
    # It would never get an answer, but a DNS server on the host could pass on what it asks.
    bridge = docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    everyone = ["255.255.255.255", "224.0.0.1"]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as service:
        # On all addresses, because a broadcast doesn't arrive at only one of them.
        service.bind(("0.0.0.0", 0))
        service.settimeout(2)
        port = str(service.getsockname()[1])
        # First prove that this test can fail: from a normal network the packets arrive.
        docker("run", "--rm", "python:3-alpine", "python3", "-c", SEND, port, bridge, *everyone)
        arrived = {service.recv(100).decode() for _ in range(3)}
        assert arrived == {bridge, *everyone}
        assert python_in(container(tiny[0], "web"), SEND, port, bridge, *everyone) == "sent"
        with pytest.raises(TimeoutError):
            service.recv(100)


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


def test_a_website_can_not_use_the_app_through_its_own_name(tiny):
    _, url = tiny
    for host in ("evil.example", "evil.example:80", "unlatched-proxy:8080"):
        answer = httpx.get(url, headers={"Host": host})
        assert answer.status_code == 403
        assert "hello from tiny" not in answer.text
    # Through `ssh -L`, the port can be another one.
    assert httpx.get(url, headers={"Host": "localhost:1"}).status_code == 200


def test_our_own_containers_have_no_power(tiny):
    status = "print(open('/proc/1/status').read().replace(chr(10), '|'))"
    for service in ("unlatched-proxy", "unlatched-dns"):
        found = python_in(container(tiny[0], service), status)
        assert re.search(r"\|CapEff:\s0+\|", found)
        assert re.search(r"\|NoNewPrivs:\s1\|", found)


def test_every_container_has_limits(tiny):
    form = "{{.HostConfig.Memory}} {{.HostConfig.PidsLimit}} {{json .HostConfig.LogConfig}}"
    for service in ("web", "cache", "unlatched-proxy", "unlatched-dns"):
        memory, programs, log = docker("inspect", "-f", form, container(tiny[0], service)).split()
        assert int(memory) > 0
        assert int(programs) > 0
        assert json.loads(log)["Config"]["max-size"]


def test_linux_stops_the_sandbox_first_if_there_is_no_memory_left(tiny):
    # All containers together can use more than this computer has. Then it is not the turn of the
    # programs of the user.
    score = "print(open('/proc/1/oom_score_adj').read())"
    for service in ("web", "cache", "unlatched-proxy", "unlatched-dns"):
        assert python_in(container(tiny[0], service), score) == "1000"


def test_we_notice_that_our_proxy_stopped(run_id, tmp_path):
    url = start(run_id, web_server(tmp_path, "exec python3 -m http.server 8000"))
    docker("kill", container(run_id, "unlatched-proxy"))
    port = int(url.rpartition(":")[2])
    # Its port is free now, and this could be any program of the user.
    other = ThreadingHTTPServer(("127.0.0.1", port), SimpleHTTPRequestHandler)
    Thread(target=other.serve_forever, daemon=True).start()
    try:
        with pytest.raises(SandboxError, match="another program"):
            sandbox.wait_until_ready(run_id, url, "web", timeout=20)
    finally:
        other.shutdown()
        other.server_close()


def web_server(tmp_path, command):
    path = tmp_path / "docker-compose.yml"
    service = {"image": "python:3-alpine", "command": ["sh", "-c", command], "expose": ["8000"]}
    path.write_text(json.dumps({"services": {"web": service}}))
    return path


def another_container(run_id, network, *args):
    """Start a container that is not a part of the app. The cleanup of the run removes it too."""
    return docker(
        *("run", "--detach", "--label", f"{LABEL}={run_id}"),
        *("--name", f"unlatched-{run_id}-other"),  # the cleanup looks at the name too
        *("--network", f"unlatched-{run_id}_{network}", *args),
    )


def test_the_proxy_never_goes_on_with_another_app(run_id, tmp_path):
    # When an app stops, its name is free. On the user's network, that can be their live app.
    url = start(run_id, web_server(tmp_path, "timeout 6 python3 -m http.server 8000; exit 1"))
    app, proxy = container(run_id, "web"), container(run_id, "unlatched-proxy")
    eventually(lambda: docker("inspect", "-f", "{{.State.Status}}", app) == "exited")
    live = another_container(
        *(run_id, "outside", "--network-alias", "web"),
        *("python:3-alpine", "python3", "-u", "-m", "http.server", "8000"),
    )
    # First prove that this test can fail: a normal program in the proxy finds that one.
    eventually(lambda: python_in(proxy, CONNECT, "web", "8000") == "connected")
    for method in ("GET", "POST"):
        for _ in range(3):
            assert httpx.request(method, url).status_code == 502
    log = sandbox.container_log(live, lines=50)
    assert "GET" not in log
    assert "POST" not in log


def test_the_proxy_only_asks_our_dns_server(tiny):
    run_id, _ = tiny
    proxy = container(run_id, "unlatched-proxy")
    lookup = "import socket; print('found', socket.gethostbyname('proxy.example.com'))"
    assert "found" not in python_in(proxy, lookup)
    file = sandbox.lookups_file(run_id)
    eventually(lambda: "proxy.example.com" in file.read_text(), timeout=5)
    # The app didn't ask for this one.
    assert "proxy.example.com" not in str(load_lookups(file, run_id, set()))


def test_an_app_that_starts_again_on_another_address_still_works(run_id, tmp_path):
    url = start(run_id, web_server(tmp_path, "exec python3 -m http.server 8000"))
    app = container(run_id, "web")
    address = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
    before = docker("inspect", "-f", address, app)
    with httpx.Client() as browser:
        assert browser.get(url).status_code == 200
        docker("stop", "--time", "1", app)
        another_container(run_id, "app", "python:3-alpine", "sleep", "60")
        assert browser.get(url).status_code == 502
        docker("start", app)
        assert docker("inspect", "-f", address, app) != before
        assert eventually(lambda: browser.get(url).status_code == 200, timeout=15)


# --- Files and real data ----------------------------------------------------


def test_nothing_in_the_sandbox_is_mounted_from_the_users_folder(tiny):
    run_id, _ = tiny
    for service in ("web", "cache"):
        mounts = json.loads(docker("inspect", "-f", "{{json .Mounts}}", container(run_id, service)))
        for mount in mounts:
            assert not mount["Source"].startswith(str(TINY.parent))


def test_a_file_that_we_leave_out_is_the_one_of_the_image(run_id, tmp_path):
    # An empty volume is a folder. Docker refuses to put that in the place of a file.
    (tmp_path / ".env").write_text("SECRET=from-the-user")
    path = tmp_path / "docker-compose.yml"
    service = {
        "image": "python:3-alpine",
        "command": ["python3", "-m", "http.server", "8000", "--directory", "/etc"],
        "volumes": ["./.env:/etc/alpine-release:ro"],
    }
    path.write_text(json.dumps({"services": {"web": service, "job": service}}))
    url = start(run_id, path)
    assert re.fullmatch(r"\d+\.\d+\S*\n", httpx.get(f"{url}/alpine-release").text)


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


@pytest.mark.parametrize("folder", ["/data", "/srv/new"])
def test_an_app_that_is_not_root_can_write_to_its_empty_volume(run_id, tmp_path, folder):
    code = f"open('{folder}/x', 'w'); import http.server as h; h.test(port=8000)"
    path = tmp_path / "docker-compose.yml"
    service = {
        "image": "python:3-alpine",
        "user": "1000:1000",
        "command": ["python3", "-c", code],
        "volumes": [f"data:{folder}"],
    }
    path.write_text(json.dumps({"services": {"web": service}, "volumes": {"data": None}}))
    assert start(run_id, path)


def test_only_a_small_file_that_the_app_made_is_read(run_id, tmp_path):
    (tmp_path / "mine.txt").write_text("from-the-user\n")
    script = """
        echo c0de-1234 > /data/code
        ln -s /data/code /data/link
        mkfifo /data/pipe
        head -c 2000 /dev/zero > /data/large
        cp /conf/mine.txt /data/copied
        ln -s /conf /data/folder
        exec python3 -m http.server 8000
    """
    path = tmp_path / "docker-compose.yml"
    service = {"image": "python:3-alpine", "command": ["sh", "-c", script], "expose": ["8000"]}
    service["volumes"] = ["./mine.txt:/conf/mine.txt:ro", "/data"]
    path.write_text(json.dumps({"services": {"web": service}}))
    start(run_id, path)
    [(app, _)] = sandbox.app_containers(run_id)

    assert sandbox.read_secret(run_id, app, "/data/code") == "c0de-1234"
    for other in (
        "/data",
        "/data/link",
        "/data/pipe",
        "/data/large",
        "/nothing",
        "/proc/1/environ",
    ):
        assert sandbox.read_secret(run_id, app, other) is None, other
    # The user's own file is never read, also not through a link or after the app copied it.
    for mine in ("/conf/mine.txt", "/data/folder/mine.txt", "/data/copied"):
        assert sandbox.read_secret(run_id, app, mine) is None, mine
    # Only from the app in this run.
    for other in (f"unlatched-{run_id}-unlatched-proxy-1", "another"):
        with pytest.raises(ValueError):
            sandbox.read_secret(run_id, other, "/data/code")


def test_an_app_that_never_answers_is_reported(run_id, tmp_path):
    path = broken(tmp_path, "import time; time.sleep(60)")
    with pytest.raises(sandbox.NoAnswer, match="did not answer"):
        start(run_id, path, timeout=3)


def test_an_app_that_only_gives_errors_did_answer(run_id, tmp_path):
    # So it listens on an address that we can reach.
    code = (
        "from http.server import *\n"
        "class App(BaseHTTPRequestHandler):\n"
        "    def do_GET(self):\n"
        "        self.send_error(503)\n"
        "HTTPServer(('', 8000), App).serve_forever()\n"
    )
    with pytest.raises(SandboxError, match="did not answer") as caught:
        start(run_id, broken(tmp_path, code), timeout=8)
    assert not isinstance(caught.value, sandbox.NoAnswer)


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


@pytest.mark.parametrize(
    "line",
    [
        'exec: "open-browser": executable file not found in $PATH',
        "/entrypoint.sh: line 3: tool: command not found",
        "/entrypoint.sh: 3: tool: not found",
        "sh: tool: not found",
    ],
)
def test_a_program_that_is_not_there_is_no_missing_file(line):
    volume = CHANGES[3:4]
    assert sandbox.causes_in_log(line, volume) == []
    # Next to it, a file that is really missing still counts.
    for missing in ("open /etc/app.conf: no such file", "/data/settings.json: not found"):
        assert sandbox.causes_in_log(f"{line}\n{missing}", volume) == volume
        assert sandbox.causes_in_log(f"{missing} {line}", volume) == volume


def test_a_script_in_a_folder_that_is_not_there_can_be_a_missing_file():
    # With a path, it can be a script from a folder of the user.
    assert sandbox.causes_in_log("sh: 1: /scripts/start: not found", CHANGES[3:4]) == CHANGES[3:4]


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
