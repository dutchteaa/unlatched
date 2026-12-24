"""The isolation check and cleanup."""

import contextlib
import socket
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest
from conftest import docker, docker_objects

from unlatched import sandbox
from unlatched.compose import LABEL
from unlatched.sandbox import SandboxError

IPV4 = {"family": "inet", "local": "172.18.0.1"}
LINK_LOCAL = {"family": "inet6", "local": "fe80::1"}


@pytest.mark.parametrize("addresses", [[], [LINK_LOCAL]])
def test_a_bridge_without_a_usable_address_is_fine(addresses):
    assert sandbox.reachable_addresses(addresses) == []


@pytest.mark.parametrize(
    "address", [IPV4, {"family": "inet6", "local": "fd00::1"}, {"family": "inet6", "local": "::1"}]
)
def test_any_other_address_on_the_bridge_is_a_problem(address):
    assert sandbox.reachable_addresses([LINK_LOCAL, address]) == [address["local"]]


@pytest.mark.parametrize("answer", ["/0", "172.18.0.2/0", "", "172.18.0.2/16172.19.0.2/16"])
def test_nothing_starts_if_the_network_of_the_app_is_not_clear(monkeypatch, tmp_path, answer):
    # The proxy may connect to everything in that network, so it must never be too large.
    monkeypatch.setattr(sandbox, "lookups_file", lambda run_id: tmp_path)
    monkeypatch.setattr(sandbox, "docker", lambda *args: "abc" if args[0] == "ps" else answer)
    with pytest.raises(SandboxError, match="network"):
        sandbox._dns_address("0123456789ab")


def test_the_dns_server_tells_which_network_the_app_has(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "lookups_file", lambda run_id: tmp_path)
    answer = "172.18.0.2/16"
    monkeypatch.setattr(sandbox, "docker", lambda *args: "abc" if args[0] == "ps" else answer)
    found = sandbox._dns_address("0123456789ab")
    assert (str(found.ip), str(found.network)) == ("172.18.0.2", "172.18.0.0/16")


@pytest.mark.parametrize("run_id", ["", "*", "../..", "0123456789ab\n", "ABCDEF012345"])
def test_cleanup_refuses_anything_that_is_not_a_run_id(run_id):
    with pytest.raises(ValueError):
        sandbox.cleanup(run_id)


def test_run_folders_are_private(state_dir):
    folder = sandbox.create_run_dir(sandbox.new_run_id())
    assert folder.is_relative_to(state_dir)
    assert folder.stat().st_mode & 0o777 == 0o700


def test_our_own_containers_are_not_a_part_of_the_app(monkeypatch):
    # The automatic browser has no service, and `docker` leaves out the space at the end.
    listing = "a-web-1 web\na-proxy-1 unlatched-proxy\na-dns-1 unlatched-dns\na-browser"
    monkeypatch.setattr(sandbox, "docker", lambda *args: listing)
    assert sandbox.app_containers("0123456789ab") == [("a-web-1", "web")]


@pytest.mark.docker
def test_this_docker_isolates_the_sandbox_and_the_check_cleans_up(run_id):
    sandbox.pull_images([sandbox.PROXY_IMAGE])
    sandbox.check_isolation(run_id)
    assert docker_objects(run_id) == []


@pytest.mark.docker
def test_the_check_fails_when_docker_ignores_the_isolated_option(run_id, monkeypatch):
    # What Docker 26.1 does: the network is created, but the host still gets an address.
    monkeypatch.setattr(sandbox, "ISOLATED_NETWORK", {"internal": True, "driver_opts": {}})
    with pytest.raises(SandboxError, match="update Docker"):
        sandbox.check_isolation(run_id)
    assert docker_objects(run_id) == []


@pytest.mark.docker
def test_the_check_fails_when_the_bridge_is_not_on_this_machine(run_id, monkeypatch):
    # For example when Docker runs in a VM or on another machine.
    monkeypatch.setattr(sandbox, "bridge_name", lambda network_id: "br-doesnotexist")
    with pytest.raises(SandboxError, match="on this machine"):
        sandbox.check_isolation(run_id)
    assert docker_objects(run_id) == []


@pytest.mark.docker
def test_the_check_fails_when_the_app_could_send_packets_to_this_machine(run_id, monkeypatch):
    # The setting of this machine is not ours to change, so pretend that it is off.
    monkeypatch.setattr(sandbox, "_filters_packets", lambda bridge: False)
    with pytest.raises(SandboxError, match="sudo sysctl -w net.ipv4.conf.default.rp_filter=2"):
        sandbox.check_isolation(run_id)
    assert docker_objects(run_id) == []


@pytest.mark.parametrize(
    ("everywhere", "here", "filters"),
    [("0", "0", False), ("0", "2", True), ("0", "1", True), ("2", "0", True)],
)
def test_the_highest_of_the_two_settings_counts(tmp_path, monkeypatch, everywhere, here, filters):
    monkeypatch.setattr(sandbox, "NETWORK_SETTINGS", tmp_path)
    for name, value in (("all", everywhere), ("br-1", here)):
        (tmp_path / name).mkdir()
        (tmp_path / name / "rp_filter").write_text(f"{value}\n")
    assert sandbox._filters_packets("br-1") == filters


@pytest.mark.docker
def test_cleanup_removes_only_this_run(run_id, state_dir):
    other = sandbox.new_run_id()
    try:
        for owner in (run_id, other):
            label = f"{LABEL}={owner}"
            docker("network", "create", "--label", label, f"unlatched-{owner}")
            docker("volume", "create", "--label", label, f"unlatched-{owner}")
            # The image has a VOLUME line, which makes a volume without our label.
            docker(
                *("run", "-d", "--label", label, "--name", f"unlatched-{owner}"),
                *("--network", f"unlatched-{owner}", "--entrypoint", "sleep"),
                *("-v", f"unlatched-{owner}:/x", "-v", "/anonymous", sandbox.PROXY_IMAGE, "60"),
            )
            sandbox.create_run_dir(owner)
        mounts = "{{range .Mounts}}{{.Name}} {{end}}"
        volumes = docker("inspect", "-f", mounts, f"unlatched-{run_id}").split()
        assert len(volumes) >= 2

        assert {run_id, other} <= set(sandbox.leftover_runs())
        sandbox.cleanup(run_id)

        assert docker_objects(run_id) == []
        assert not set(volumes) & set(docker("volume", "ls", "-q").split())
        assert not (state_dir / run_id).exists()
        assert len(docker_objects(other)) == 3
        assert (state_dir / other).exists()
        assert run_id not in sandbox.leftover_runs()
        sandbox.cleanup(run_id)  # a second time is harmless
    finally:
        sandbox.cleanup(other)


def someone_else(label, name):
    """Make what a live app can look like: an image can bring our label with it."""
    docker("network", "create", "--label", label, f"{name}-net")
    docker("volume", "create", "--label", label, f"{name}-data")
    docker(
        *("run", "-d", "--label", label, "--name", name, "--network", f"{name}-net"),
        *("-v", f"{name}-data:/x", "-v", "/anonymous", "--entrypoint", "sleep"),
        *(sandbox.PROXY_IMAGE, "60"),
    )
    names = [f"{name}-net", f"{name}-data", name]
    mounts = "{{range .Mounts}}{{.Name}} {{end}}"
    return names, docker("inspect", "-f", mounts, name).split()


def everything():
    form = ("--format", "{{.Name}}")
    containers = docker("ps", "--all", "--format", "{{.Names}}").split()
    networks = docker("network", "ls", *form).split()
    return {*containers, *networks, *docker("volume", "ls", *form).split()}


@pytest.mark.docker
@pytest.mark.parametrize("known", [True, False], ids=["a run of ours", "no run of ours"])
def test_cleanup_never_removes_what_only_has_our_label(run_id, state_dir, known):
    name = f"live-{run_id}"
    names, volumes = someone_else(f"{LABEL}={run_id}", name)
    try:
        if known:  # for example an image that someone made from a container of this run
            sandbox.create_run_dir(run_id)
            docker("network", "create", "--label", f"{LABEL}={run_id}", f"unlatched-{run_id}_app")
        assert (run_id in sandbox.leftover_runs()) == known
        assert set(names) <= set(sandbox.not_ours())
        sandbox.cleanup(run_id)
        assert {*names, *volumes} <= everything()
        assert f"unlatched-{run_id}_app" not in everything()
        assert docker("inspect", "-f", "{{.State.Running}}", name) == "true"
    finally:
        docker("rm", "--force", "--volumes", name)
        docker("network", "rm", f"{name}-net")
        docker("volume", "rm", f"{name}-data")


def test_only_a_folder_that_we_made_is_a_run(state_dir, monkeypatch):
    monkeypatch.setattr(sandbox, "docker", lambda *args: "")
    run = sandbox.new_run_id()
    sandbox.create_run_dir(run)
    (state_dir / "something").mkdir()
    (state_dir / "0123456789ab").write_text("a file")
    assert sandbox.leftover_runs() == [run]


@pytest.mark.parametrize(
    ("name", "ours"),
    [
        ("unlatched-0123456789ab-web-1", True),
        ("unlatched-0123456789ab_app", True),
        ("unlatched-0123456789ab-check", True),
        ("live", False),
        ("live-unlatched-0123456789ab-web-1", False),
        ("unlatched-ba9876543210-web-1", False),
        ("live,other/unlatched-0123456789ab-web-1", False),
    ],
)
def test_our_label_needs_our_name_too(monkeypatch, name, ours):
    calls = []

    def docker(*args):
        calls.append(args)
        return "" if "rm" in args or ("rm", "--force") == args[:2] else f"id1 {name}"

    monkeypatch.setattr(sandbox, "docker", docker)
    monkeypatch.setattr(sandbox.time, "sleep", lambda seconds: None)
    with contextlib.suppress(SandboxError):  # this Docker never removes anything
        sandbox._remove_docker_objects("0123456789ab")
    assert any("rm" in args for args in calls) == ours


@pytest.fixture
def endless():
    """An app with a start page that never ends. After 8 seconds it gives up, for this test."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Encoding", self.server.encoding)
            self.end_headers()
            end = time.monotonic() + 8
            with contextlib.suppress(OSError):
                while time.monotonic() < end:
                    self.wfile.write(b"x" * 1000)
                    self.server.sent += 1000
                    time.sleep(0.001)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.sent, server.encoding = 0, "identity"
    server.daemon_threads = True
    Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize("encoding", ["identity", "gzip"])  # we don't unpack it either
def test_a_start_page_that_never_ends_is_ready_at_once(endless, monkeypatch, encoding):
    endless.encoding = encoding
    monkeypatch.setattr(sandbox, "_states", lambda run_id, name: ["running"])
    started = time.monotonic()
    sandbox.wait_until_ready("0123456789ab", f"http://127.0.0.1:{endless.server_port}", "web")
    assert time.monotonic() - started < 3
    time.sleep(0.5)
    # It stopped reading too, and doesn't only leave it for later.
    sent = endless.sent
    time.sleep(0.5)
    assert endless.sent == sent


def test_the_sandbox_never_gets_a_port_from_the_compose_file(monkeypatch):
    # The proxy would send requests to our own address to another part of the app.
    ports = iter([8000, 8001, 40000])
    server = SimpleNamespace(getsockname=lambda: ("127.0.0.1", next(ports)))
    monkeypatch.setattr(socket, "create_server", lambda *_: contextlib.nullcontext(server))
    assert sandbox.free_port(avoid={8000, 8001}) == 40000
