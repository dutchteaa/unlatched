"""Tests for the pure part: what the sandbox version of a compose file looks like.

`project` is what `docker compose config --format json` returns, so no Docker is needed here.
"""

import builtins
import contextlib
import io
import json
import os
import pwd
import re
import time
from ipaddress import ip_interface
from pathlib import Path
from threading import Timer
from types import SimpleNamespace

import pytest

from unlatched import compose
from unlatched.compose import (
    LABEL,
    BuiltImage,
    ComposeError,
    add_dns,
    add_limits,
    add_proxy,
    build_sandbox,
    check_files,
    check_raw,
    entry_candidates,
    env_file_paths,
    find_real_addresses,
    is_an_address,
    local_address,
    local_places,
    only_docker_knows,
    other_ports,
    own_ports,
    published_ports,
    untested_ports,
    use_dns,
)

RUN = "0123456789ab"


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "app"
    path.mkdir()
    return path


@pytest.fixture
def build(folder, tmp_path):
    """Build the sandbox version of a project with one service called `web`."""

    def _build(web=None, others=None, volumes=None, **options):
        services = {"web": {"image": "app:1", **(web or {})}, **(others or {})}
        project = {"name": "app", "services": services, "volumes": volumes or {}}
        return build_sandbox(
            project, compose_dir=folder, run_id=RUN, run_dir=tmp_path / "run", **options
        )

    return _build


def web(sandbox):
    return sandbox.compose["services"]["web"]


def change(sandbox, key):
    found = [c for c in sandbox.changes if c.key == key]
    assert found, f"{key} is not in the list of changes"
    return found[0]


def bind(source, target="/data", **extra):
    return {"type": "bind", "source": str(source), "target": target, **extra}


# --- The raw file -----------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "include: [other.yml]\nservices: {}",
        "x-a: &a {include: [other.yml]}\n<<: *a\nservices: {}",
        "x-a: &a {include: [other.yml]}\n<<: [*a]\nservices: {}",
        "x-a: &a {include: [o.yml]}\nx-b: &b {<<: *a}\n<<: *b\nservices: {}",
        "services: {}\n---\ninclude: [other.yml]",
    ],
    ids=["plain", "merge", "merge list", "nested merge", "second document"],
)
def test_include_is_refused(text):
    with pytest.raises(ComposeError, match="include"):
        check_raw(text)


@pytest.mark.parametrize(
    "text",
    [
        "!!binary aW5jbHVkZQ==: [other.yml]\nservices: {}",
        "%TAG !y! tag:yaml.org,2002:\n---\n!y!binary aW5jbHVkZQ==: [other.yml]\nservices: {}",
        "services: {a: {!!binary ZXh0ZW5kcw==: {file: base.yml, service: b}}}",
        "services: {a: {extends: {!!binary ZmlsZQ==: base.yml, service: b}}}",
        "services: {a: {extends: {file: !!binary YmFzZS55bWw=, service: b}}}",
        "!mine services: {}",
        "services: {a: {? [x] : 1}}",
        # Compose merges each of these, so it sees an `include` in there.
        "x-a: &a {include: [other.yml]}\n!!merge x: *a\nservices: {}",
        "x-a: &a {include: [other.yml]}\n!<tag:yaml.org,2002:merge> x: *a\nservices: {}",
        "x-a: &a {file: ../live/c.yml}\nservices: {a: {extends: {!!merge x: *a, service: b}}}",
    ],
)
def test_a_key_that_compose_can_read_in_another_way_is_refused(text):
    with pytest.raises(ComposeError, match="unusual way"):
        check_raw(text)


def test_a_normal_merge_is_fine():
    check_raw("x-a: &a {image: a}\nservices: {a: {<<: *a}, b: {!!merge <<: [*a]}, c: {'<<': *a}}")


def test_normal_keys_that_are_not_text_are_fine():
    check_raw("services: {1: {image: a, labels: {8080: x, yes: y, 1.5: z, 2026-01-02: d, ~: n}}}")


def test_a_small_file_can_not_keep_us_busy():
    lines = ["x-0: &a0 {k: v}"]
    lines += [f"x-{n}: &a{n} {{<<: [*a{n - 1}, *a{n - 1}]}}" for n in range(1, 60)]
    started = time.monotonic()
    check_raw("\n".join([*lines, "<<: *a59", "services: {}"]))
    check_raw("x-a: &a {me: *a}\nservices: {}")
    assert time.monotonic() - started < 2


# --- Files that a compose file extends --------------------------------------


def extending(folder, file, name="docker-compose.yml"):
    path = folder / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"services": {"a": {"extends": {"file": file, "service": "b"}}}}))
    return path


def test_we_get_exactly_what_was_checked(folder):
    (folder / "base.yml").write_bytes(b"services: {b: {image: x}} # \xc3\xa9\r\n")
    path = extending(folder, "base.yml")
    assert check_files(path) == {file: file.read_bytes() for file in (path, folder / "base.yml")}


def test_a_pipe_or_a_device_is_not_a_compose_file(folder):
    pipe, device = folder / "pipe.yml", folder / "device.yml"
    os.mkfifo(pipe)
    device.symlink_to("/dev/null")  # with /dev/zero, a mistake here would fill the memory
    end = Timer(1, os.close, [os.open(pipe, os.O_RDWR)])  # so a mistake can't wait forever
    end.start()
    for file in (pipe, device):
        with pytest.raises(ComposeError, match="not a normal file"):
            check_files(file)
    end.join()


@pytest.mark.parametrize("name", ["docker-compose.yml", "base.yml"])
def test_a_very_large_compose_file_is_refused(folder, name):
    path = extending(folder, "base.yml")
    (folder / name).write_text("services: {b: {image: x}}\n" + "#" * 1024 * 1024)
    with pytest.raises(ComposeError, match="larger than 1 MB"):
        check_files(path)


def test_a_file_that_becomes_a_link_after_the_check_is_not_read(folder, tmp_path, monkeypatch):
    live = tmp_path / "live.yml"
    live.write_text("services: {b: {image: x, environment: {PASS: real}}}")
    (folder / "base.yml").write_text("services: {b: {image: x}}")
    path, read = extending(folder, "base.yml"), compose._read

    def swap(file, *args):
        if file.name == "base.yml":
            file.unlink()
            file.symlink_to(live)
        return read(file, *args)

    monkeypatch.setattr(compose, "_read", swap)
    with pytest.raises(ComposeError, match="changed"):
        check_files(path)


def test_the_compose_file_itself_can_be_a_link(folder, tmp_path):
    (tmp_path / "real.yml").write_text("services: {b: {image: x}}")
    (folder / "docker-compose.yml").symlink_to(tmp_path / "real.yml")
    assert check_files(folder / "docker-compose.yml")


def test_a_long_text_in_a_setting_is_not_slow():
    # Every letter can be the start of a `scheme://`.
    project = {"services": {"web": {"environment": {"A": "a" * 200_000, "B": "a-." * 60_000}}}}
    started = time.process_time()
    assert find_real_addresses(project, "127.0.0.1:4000") == []
    assert time.process_time() - started < 2


@pytest.mark.parametrize(
    ("value", "suggestion"),
    [
        ("-Durl=-https://cloud.example.com/x", "-Durl=-http://PUBLIC/x"),
        ("1https://cloud.example.com", "1http://PUBLIC"),
        ("jdbc:postgresql://db.example.com:5432/a", "jdbc:postgresql://127.0.0.1:5432/a"),
        ("a" * 50 + "://db.example.com/a", "a" * 50 + "://127.0.0.1/a"),
    ],
)
def test_an_address_is_found_whatever_is_in_front_of_it(value, suggestion):
    project = {"services": {"web": {"environment": {"A": value}}}}
    [found] = find_real_addresses(project, "127.0.0.1:4000")
    assert found.suggestion == suggestion.replace("PUBLIC", "127.0.0.1:4000")


@pytest.mark.parametrize(
    ("expose", "ports"),
    [
        (["80", "90-92", "53/udp", "443/tcp"], [80, 90, 91, 92, 443]),
        # `${NOPE}` without a value leaves nothing.
        (["", "/tcp", "80-", "-", "a-b", "8080"], [80, 8080]),
        (["65535-70000", "70000", "1-4000000000", "9" * 5000, "80-" + "9" * 5000], [65535]),
    ],
)
def test_only_real_ports_count(expose, ports):
    project = {"services": {"web": {"image": "a", "expose": expose}}}
    assert entry_candidates(project) == [("web", port) for port in ports if port != 443]


def test_many_ranges_of_ports_can_not_fill_the_memory():
    # Compose keeps a range as one short text, so a small file can have millions of ports.
    ranges = [f"{first}-65535" for first in range(1, 300)]
    services = {f"app{number}": {"image": "a", "expose": ranges} for number in range(300)}
    started = time.process_time()
    found = entry_candidates({"services": {"web": {"image": "a", "expose": ["80"]}, **services}})
    assert found[0] == ("web", 80)
    assert len(found) <= 100_000
    assert time.process_time() - started < 2


def test_very_deep_yaml_gets_a_clear_error():
    for text in ("services: " + "[" * 5000 + "]" * 5000, "a: " + "{a: " * 5000 + "}" * 5000):
        with pytest.raises(ComposeError, match="too many"):
            check_raw(text)


@pytest.mark.parametrize("file", ["base.yml", "./base.yml", "sub/base.yml", "./v1.2/base-1.yml"])
def test_a_file_in_the_same_folder_can_be_extended(folder, file):
    for name in ("base.yml", "sub/base.yml", "v1.2/base-1.yml"):
        (folder / name).parent.mkdir(exist_ok=True)
        (folder / name).write_text("services: {b: {image: x}}")
    check_files(extending(folder, file))
    # From a folder in it, one folder up is still inside.
    extending(folder, "../base.yml", "sub/again.yml")
    check_files(extending(folder, "sub/again.yml"))


def test_a_file_that_extends_another_one_counts_from_its_own_folder(folder):
    extending(folder, "more.yml", "sub/base.yml")
    path = extending(folder, "sub/base.yml")
    with pytest.raises(ComposeError, match="more.yml"):
        check_files(path)
    (folder / "sub" / "more.yml").write_text("services: {b: {image: x}}")
    check_files(path)


REMOTE = [
    *("http://127.0.0.1:1/x.git", "https://example.com/x.git#main:sub", "git://example.com/x"),
    *("ssh://git@example.com/x", "git@example.com:me/x.git", "oci://example.com/x"),
    *("github.com/me/x", "GitHub.com/me/x", "${WHERE:-http://example.com/x.git}", "$WHERE"),
]


@pytest.mark.parametrize("file", REMOTE)
def test_a_file_from_somewhere_else_is_never_extended(folder, file):
    with pytest.raises(ComposeError, match="extends"):
        check_files(extending(folder, file))
    # Also not through a file of our own, or if there is a file with that name here.
    extending(folder, file, "base.yml")
    with pytest.raises(ComposeError, match="extends"):
        check_files(extending(folder, "base.yml"))
    (folder / "github.com" / "me").mkdir(parents=True)
    (folder / "github.com" / "me" / "x").write_text("services: {b: {image: x}}")
    with pytest.raises(ComposeError, match="extends"):
        check_files(extending(folder, file))


@pytest.mark.parametrize(
    "text",
    [
        "services: {a: {extends: !override {file: 'http://e.example/x.git', service: b}}}",
        "x-e: &e {file: 'http://e.example/x.git'}\nservices: {a: {extends: {<<: *e, service: b}}}",
        "x-s: &s {extends: {file: 'http://e.example/x.git'}}\nservices: {a: {<<: [*s]}}",
        "services: {}\n---\nservices: {a: {extends: {file: 'http://e.example/x.git'}}}",
    ],
)
def test_extends_is_found_however_it_is_written(folder, text):
    path = folder / "docker-compose.yml"
    path.write_text(text)
    with pytest.raises(ComposeError, match="extends"):
        check_files(path)


# Compose can read each of these in another way than we do, now or in a later version.
STRANGE = [
    *("~/base.yml", "~/../../home/me/live/c.yml", "~root/base.yml", "./~/base.yml", "a/~/base.yml"),
    *("/base.yml", "//base.yml", "a//base.yml", "a/./base.yml", "a/../base.yml", "a/..", ".", ""),
    *(
        "base.yml ",
        " base.yml",
        "a b.yml",
        "base.yml\\",
        "a\\base.yml",
        "base.yml\n",
        "b\u00e4se.yml",
    ),
    *(
        "base.yml#x",
        "base.yml?x",
        "%2e%2e/base.yml",
        "a,b.yml",
        "*.yml",
        "v1.2/base.yml",
        "\x1b[2J",
    ),
]


@pytest.mark.parametrize("file", STRANGE)
def test_only_a_plain_name_can_be_extended(folder, file):
    # A harmless file on the place where we would look must not help.
    with contextlib.suppress(OSError, ValueError):
        decoy = Path(os.path.normpath(folder / file.lstrip("/")))
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_text("services: {b: {image: x}}")
    (folder / "sub").mkdir(exist_ok=True)
    extending(folder, file, "sub/nested.yml")
    for path in (extending(folder, file), extending(folder, "sub/nested.yml", "other.yml")):
        with pytest.raises(ComposeError, match="extends") as error:
            check_files(path)
        assert str(error.value).isprintable()


def test_an_address_that_only_appears_after_compose_shortens_it_is_refused(folder):
    # From a folder deeper, `../github.com/a/b` is `github.com/a/b`, and Compose downloads that.
    decoy = folder / "github.com" / "a" / "b"
    decoy.parent.mkdir(parents=True)
    decoy.write_text("services: {b: {image: x}}")
    for depth, name in (("sub", "../"), ("sub/deep", "../../"), ("sub", "./../")):
        (folder / depth).mkdir(parents=True, exist_ok=True)
        extending(folder, f"{name}github.com/a/b", f"{depth}/base.yml")
        with pytest.raises(ComposeError, match="github.com"):
            check_files(extending(folder, f"{depth}/base.yml"))


def test_a_folder_with_a_dot_gets_a_hint(folder):
    with pytest.raises(ComposeError, match=r"dot in its name.*`\./`"):
        check_files(extending(folder, "conf.d/base.yml"))


def test_a_variable_in_the_name_of_a_file_is_explained(folder):
    with pytest.raises(ComposeError, match="variable"):
        check_files(extending(folder, "${FOLDER:-.}/base.yml"))


def test_a_folder_that_is_a_link_does_not_change_which_file_it_is(folder):
    # `..` can count from the link, or from the folder behind it.
    (folder / "a" / "b").mkdir(parents=True)
    (folder / "link").symlink_to("a/b")
    for name in ("base.yml", "a/base.yml"):
        (folder / name).write_text("services: {b: {image: x}}")
    extending(folder, "../base.yml", "a/b/nested.yml")
    check_files(extending(folder, "a/b/nested.yml"))
    with pytest.raises(ComposeError, match="extends"):
        check_files(extending(folder, "link/nested.yml"))


@pytest.mark.parametrize(
    "text",
    [
        "services: {a: {image: x, label_file: labels.txt}}",
        "services: {a: {image: x, pre_start: [{image: y, label_file: [labels.txt]}]}}",
        "jobs: {a: {image: x, label_file: labels.txt}}",
        "x-a: &a {label_file: labels.txt}\nservices: {a: {<<: *a, image: x}}",
        '{"services": {"a": {"image": "x", "label_\\u0066ile": "labels.txt"}}}',
    ],
)
def test_a_file_with_labels_is_refused(folder, text):
    # Compose reads it before we can leave it out, and it can be any file of the user.
    path = folder / "base.yml"
    path.write_text(text)
    for file in (path, extending(folder, "base.yml")):
        with pytest.raises(ComposeError, match="label_file.*[Rr]emove"):
            check_files(file)


def test_the_folder_of_another_app_is_not_extended(folder, tmp_path):
    other = tmp_path / "live"
    other.mkdir()
    (other / "docker-compose.yml").write_text("services: {b: {image: x}}")
    with pytest.raises(ComposeError, match="outside"):
        check_files(extending(folder, "../live/docker-compose.yml"))
    with pytest.raises(ComposeError, match="extends"):
        check_files(extending(folder, str(other / "docker-compose.yml")))
    (folder / "base.yml").symlink_to(other / "docker-compose.yml")
    with pytest.raises(ComposeError, match="outside"):
        check_files(extending(folder, "base.yml"))


@pytest.mark.parametrize("file", [".env", "prod.env", ".env.local"])
def test_an_env_file_is_not_extended(folder, file):
    (folder / file).write_text("PASSWORD=real")
    with pytest.raises(ComposeError, match="real secrets"):
        check_files(extending(folder, file))


def test_files_that_extend_each_other_do_not_keep_us_busy(folder):
    extending(folder, "docker-compose.yml", "base.yml")
    check_files(extending(folder, "base.yml"))


def test_include_is_refused_in_an_extended_file_too(folder):
    (folder / "base.yml").write_text("include: [other.yml]\nservices: {b: {image: x}}")
    with pytest.raises(ComposeError, match="include"):
        check_files(extending(folder, "base.yml"))


def test_include_elsewhere_is_fine():
    check_raw("services: {web: {image: a, environment: {include: x}}}")


def test_compose_only_yaml_tags_are_accepted():
    check_raw("services: {web: {image: a, ports: !reset []}}")


@pytest.mark.parametrize("text", ["", "- a\n- b", "a: [", "just text"])
def test_files_that_are_not_compose_files_get_a_clear_error(text):
    with pytest.raises(ComposeError):
        check_raw(text)


# --- Keys -------------------------------------------------------------------


def test_allowed_keys_are_copied(build):
    kept = {
        "command": ["serve"],
        "entrypoint": ["/start"],
        "environment": {"A": "1"},
        "expose": ["80"],
        "healthcheck": {"test": ["CMD", "true"]},
        "depends_on": {"db": {"condition": "service_started", "required": True}},
        "working_dir": "/srv",
        "user": "1000",
        "tmpfs": ["/run"],
        "shm_size": "64m",
        "ulimits": {"nofile": 1024},
    }
    result = web(build(kept, others={"db": {"image": "db:1"}}))
    assert {k: result[k] for k in kept} == kept
    assert result["image"] == "app:1"


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("privileged", True),
        ("cap_add", ["NET_ADMIN"]),
        ("devices", [{"source": "/dev/x", "target": "/dev/x"}]),
        ("network_mode", "host"),
        ("pid", "host"),
        ("ipc", "host"),
    ],
)
def test_keys_that_ask_for_host_power_are_dropped_and_flagged(build, key, value):
    sandbox = build({key: value})
    assert key not in web(sandbox)
    assert change(sandbox, key).host_power


def test_only_limits_that_apps_need_are_copied(build):
    # With one of these three, a program of the app can take all processors for itself.
    fine = {"nofile": {"soft": 1, "hard": 2}, "nproc": 9, "memlock": -1, "core": 0, "stack": 1}
    power = {"rtprio": 99, "rttime": 9, "nice": 40}
    sandbox = build({"ulimits": {**fine, **power, "fsize": 9, "a_new_one": 1}})
    assert web(sandbox)["ulimits"] == fine
    for name in (*power, "fsize", "a_new_one"):
        found = change(sandbox, f"ulimits.{name}")
        assert found.what == "removed"
        assert found.host_power == (name in power)
    assert not [c for c in sandbox.changes if c.key.endswith(tuple(fine))]
    assert "ulimits" not in web(build({"ulimits": {"rtprio": 99}}))


@pytest.mark.parametrize(
    ("policy", "ours"),
    [
        ("always", 8),
        ("unless-stopped", 8),
        ("on-failure", 8),
        ("on-failure:3", 3),
        ("on-failure:20", 8),
        ("on-failure:0", 8),  # to Docker, this means "without an end"
    ],
)
def test_an_app_may_start_again_a_few_times(build, policy, ours):
    # Many apps stop if their database is not ready yet. But never without an end.
    sandbox = build({"restart": policy})
    assert web(sandbox)["restart"] == f"on-failure:{ours}"
    found = change(sandbox, "restart")
    assert found.what == f"only while the app starts, and at most {ours} times"
    assert not found.warning and not found.host_power


@pytest.mark.parametrize("policy", ["no", "something-new", "on-failure:x", {"a": "b"}])
def test_an_app_that_may_not_start_again_does_not(build, policy):
    sandbox = build({"restart": policy})
    assert "restart" not in web(sandbox)
    assert change(sandbox, "restart").what == "removed"
    assert "restart" not in web(build({}))


@pytest.mark.parametrize("key", ["extra_hosts", "sysctls", "some_new_key"])
def test_any_other_key_is_dropped_and_listed(build, key):
    sandbox = build({key: {"a": "b"}})
    assert key not in web(sandbox)
    assert not change(sandbox, key).host_power


def test_the_users_labels_are_replaced_by_ours(build):
    sandbox = build({"labels": {"a": "b"}})
    assert web(sandbox)["labels"] == {LABEL: RUN}
    assert change(sandbox, "labels")


def test_an_empty_entrypoint_is_kept(build):
    # `entrypoint: []` means "ignore the one in the image", which is not the same as no value.
    assert web(build({"entrypoint": []}))["entrypoint"] == []


def test_empty_keys_are_not_listed(build):
    sandbox = build({"command": None, "entrypoint": None, "privileged": False, "labels": {}})
    assert [c for c in sandbox.changes if c.key != "image"] == []
    assert "command" not in web(sandbox)


def test_ports_are_dropped(build):
    sandbox = build({"ports": [{"target": 80, "published": "8080", "protocol": "tcp"}]})
    assert "ports" not in web(sandbox)
    assert change(sandbox, "ports")


def test_build_without_image_stops(build):
    with pytest.raises(ComposeError, match="web.*docker compose build"):
        build({"image": None, "build": {"context": "."}})


def test_build_next_to_an_image_warns_about_downloading(build):
    sandbox = build({"build": {"context": "."}})
    assert "build" not in web(sandbox)
    found = change(sandbox, "build")
    assert found.warning
    assert not found.host_power
    assert "`app:1`" in found.what
    assert "docker compose build" in found.what
    assert "someone else's image" in found.what
    # Without `build:`, a normal image does not get this warning.
    plain = build()
    assert not any(c.key == "build" or c.warning for c in plain.changes)


def test_a_built_image_lists_its_date_and_env_warning(folder, tmp_path):
    image_id = "sha256:" + "a" * 64
    project = {
        "name": "app",
        "services": {"web": {"image": image_id, "build": {"context": "."}}},
    }
    sandbox = build_sandbox(
        project,
        compose_dir=folder,
        run_id=RUN,
        run_dir=tmp_path / "run",
        built={"web": BuiltImage("app-web", "2026-12-24")},
    )
    assert web(sandbox)["image"] == image_id
    assert "build" not in web(sandbox)
    assert set(sandbox.compose) == {"services", "networks", "volumes"}
    build_changes = [c for c in sandbox.changes if c.key == "build"]
    assert len(build_changes) == 1
    assert "`app-web`" in build_changes[0].what
    assert "2026-12-24" in build_changes[0].what
    assert ".env" in build_changes[0].what
    assert not build_changes[0].warning
    assert not build_changes[0].host_power


def test_the_sandbox_file_has_no_top_level_keys_we_did_not_choose(build):
    assert set(build().compose) == {"services", "networks", "volumes"}


# --- Network ----------------------------------------------------------------


def test_the_app_network_is_isolated(build):
    network = build().compose["networks"]["app"]
    assert network["internal"] is True
    assert network["enable_ipv6"] is False
    assert network["driver_opts"] == {
        "com.docker.network.bridge.gateway_mode_ipv4": "isolated",
    }


def test_every_app_container_loses_raw_sockets(build):
    sandbox = build(others={"db": {"image": "db:1"}})
    assert all(s["cap_drop"] == ["NET_RAW"] for s in sandbox.compose["services"].values())


def test_old_names_become_aliases(build):
    sandbox = build(
        {
            "container_name": "my_web",
            "networks": {"front": {"aliases": ["www"]}, "back": {"aliases": ["www", "api"]}},
        }
    )
    assert web(sandbox)["networks"] == {"app": {"aliases": ["my_web", "www", "api"]}}
    assert "container_name" not in web(sandbox)


def test_the_hosts_dns_search_domain_does_not_reach_the_app(build):
    assert web(build())["dns_search"] == ["."]


def test_everything_we_create_has_the_run_label(build):
    sandbox = build({"volumes": [{"type": "volume", "source": "data", "target": "/d"}]})
    compose = sandbox.compose
    for thing in ("services", "networks", "volumes"):
        assert compose[thing]
        assert all(t["labels"] == {LABEL: RUN} for t in compose[thing].values())


# --- Volumes and files ------------------------------------------------------


def test_external_and_named_volumes_become_new_ones(build):
    sandbox = build(
        {
            "volumes": [
                {"type": "volume", "source": "data", "target": "/d", "volume": {"subpath": "x"}},
                {"type": "volume", "source": "cache", "target": "/c", "read_only": True},
            ]
        },
        volumes={
            "data": {"name": "realdata", "external": True},
            # A "volume" that is really a bind mount of a folder on the host.
            "cache": {"driver_opts": {"type": "none", "o": "bind", "device": "/srv/real"}},
        },
    )
    assert web(sandbox)["volumes"] == [
        {"type": "volume", "source": "vol1", "target": "/d"},
        {"type": "volume", "source": "vol2", "target": "/c", "read_only": True},
    ]
    assert list(sandbox.compose["volumes"]) == ["vol1", "vol2"]
    text = json.dumps(sandbox.compose)
    assert "realdata" not in text
    assert "/srv/real" not in text


def test_services_that_shared_a_volume_still_share_it(build):
    data = {"type": "volume", "source": "data", "target": "/d"}
    sandbox = build({"volumes": [data]}, others={"job": {"image": "j", "volumes": [data]}})
    services = sandbox.compose["services"]
    assert services["web"]["volumes"] == services["job"]["volumes"]


def test_anonymous_volumes_do_not_share(build):
    sandbox = build({"volumes": [{"type": "volume", "target": t} for t in ("/a", "/b")]})
    assert [v["source"] for v in web(sandbox)["volumes"]] == ["vol1", "vol2"]


def test_a_tmpfs_mount_stays_a_tmpfs(build):
    sandbox = build({"volumes": [{"type": "tmpfs", "target": "/t"}]})
    assert web(sandbox)["volumes"] == [{"type": "tmpfs", "target": "/t"}]


def test_a_small_file_is_mounted_from_a_copy(build, folder, tmp_path):
    (folder / "app.conf").write_text("x")
    sandbox = build({"volumes": [bind(folder / "app.conf", "/etc/app.conf", read_only=True)]})
    [copy] = sandbox.copies
    assert copy.source == folder / "app.conf"
    assert copy.target.is_relative_to(tmp_path / "run")
    assert web(sandbox)["volumes"] == [
        {
            "type": "bind",
            "source": str(copy.target),
            "target": "/etc/app.conf",
            "read_only": True,
            "bind": {"create_host_path": False},
        }
    ]
    assert "app.conf" in change(sandbox, "volumes").what


def test_files_with_the_same_name_get_separate_copies(build, folder):
    for name in ("a", "b"):
        (folder / name).mkdir()
        (folder / name / "app.conf").write_text(name)
    sandbox = build({"volumes": [bind(folder / n / "app.conf", f"/{n}.conf") for n in ("a", "b")]})
    assert len({c.target for c in sandbox.copies}) == 2


def assert_replaced_by_an_empty_volume(sandbox):
    assert sandbox.copies == []
    assert web(sandbox)["volumes"] == [{"type": "volume", "source": "vol1", "target": "/data"}]
    assert change(sandbox, "volumes").warning


def assert_left_out(sandbox):
    """The app then has the file of its own image, because an empty volume is always a folder."""
    assert sandbox.copies == []
    assert "volumes" not in web(sandbox)
    assert not sandbox.compose["volumes"]
    assert change(sandbox, "volumes").warning


def test_a_symlink_to_a_file_inside_the_folder_is_copied(build, folder):
    (folder / "real.conf").write_text("x")
    (folder / "link.conf").symlink_to("real.conf")
    sandbox = build({"volumes": [bind(folder / "link.conf")]})
    assert sandbox.copies[0].source == folder / "real.conf"


def test_a_symlink_that_leads_outside_is_refused(build, folder, tmp_path):
    (tmp_path / "private.conf").write_text("x")
    (folder / "link.conf").symlink_to(tmp_path / "private.conf")
    sandbox = build({"volumes": [bind(folder / "link.conf")]})
    assert_left_out(sandbox)
    assert "outside" in change(sandbox, "volumes").what


def test_a_file_behind_a_symlinked_folder_is_refused(build, folder, tmp_path):
    (tmp_path / "private").mkdir()
    (tmp_path / "private" / "app.conf").write_text("x")
    (folder / "conf").symlink_to(tmp_path / "private")
    assert_left_out(
        build({"volumes": [bind(folder / "conf" / "app.conf")]}),
    )


def test_a_compose_folder_reached_through_a_symlink_still_works(folder, tmp_path):
    (folder / "app.conf").write_text("x")
    link = tmp_path / "link"
    link.symlink_to(folder)
    sandbox = build_sandbox(
        {"services": {"web": {"image": "a", "volumes": [bind(link / "app.conf")]}}},
        compose_dir=link,
        run_id=RUN,
        run_dir=tmp_path / "run",
    )
    assert len(sandbox.copies) == 1


def test_a_file_outside_the_folder_is_not_copied(build, tmp_path):
    (tmp_path / "private.conf").write_text("x")
    assert_left_out(build({"volumes": [bind(tmp_path / "private.conf")]}))


@pytest.mark.parametrize("target", ["/etc/localtime", "/etc/timezone", "/etc//localtime"])
def test_the_time_zone_of_this_computer_is_left_out(build, tmp_path, target):
    # An empty volume is a folder. In the image this is a file, and then Docker refuses to start it.
    for source in ("/etc/localtime", tmp_path / "missing"):
        sandbox = build({"volumes": [bind(source, target), bind(tmp_path, "/data")]})
        [mount] = web(sandbox)["volumes"]
        assert (mount["target"], sandbox.copies) == ("/data", [])
        [left_out, other] = [c for c in sandbox.changes if c.key == "volumes"]
        assert "/data starts empty" in other.what and other.warning
        assert target in left_out.what and "empty" not in left_out.what
        assert "time zone" in left_out.what


def test_only_the_place_makes_it_the_time_zone(build, tmp_path):
    # The name on this computer says nothing about what the image has in that place.
    sandbox = build({"volumes": [bind(tmp_path / "gone" / "localtime")]})
    assert_replaced_by_an_empty_volume(sandbox)


def test_a_time_zone_that_belongs_to_the_project_is_still_copied(build, folder):
    (folder / "localtime").write_text("x")
    sandbox = build({"volumes": [bind(folder / "localtime", "/etc/localtime")]})
    assert len(sandbox.copies) == len(web(sandbox)["volumes"]) == 1


def test_a_folder_is_not_mounted(build, folder):
    (folder / "photos").mkdir()
    sandbox = build({"volumes": [bind(folder / "photos")]})
    assert_replaced_by_an_empty_volume(sandbox)
    assert "it is a folder" in change(sandbox, "volumes").what
    assert "regular file" not in change(sandbox, "volumes").what


def test_a_big_file_is_not_copied(build, folder):
    (folder / "big.db").write_bytes(b"x" * (1024 * 1024 + 1))
    assert_left_out(build({"volumes": [bind(folder / "big.db")]}))


def test_a_missing_file_becomes_an_empty_volume(build, folder):
    assert_replaced_by_an_empty_volume(build({"volumes": [bind(folder / "gone")]}))


def test_a_pipe_is_not_copied(build, folder):
    os.mkfifo(folder / "pipe")
    sandbox = build({"volumes": [bind(folder / "pipe")]})
    assert_replaced_by_an_empty_volume(sandbox)
    assert "it is not a regular file" in change(sandbox, "volumes").what


def test_two_services_with_the_same_file_both_leave_it_out(build, folder):
    (folder / ".env").write_text("SECRET=1")
    (folder / "photos").mkdir()
    mounts = [bind(folder / ".env", "/app/.env", read_only=True), bind(folder / "photos")]
    sandbox = build({"volumes": mounts}, others={"job": {"image": "j", "volumes": mounts}})
    for service in ("web", "job"):
        [mount] = sandbox.compose["services"][service]["volumes"]
        assert (mount["type"], mount["target"]) == ("volume", "/data")
        notes = [c.what for c in sandbox.changes if (c.service, c.key) == (service, "volumes")]
        [left_out, folder_note] = notes
        assert "env file" in left_out and "/app/.env" in left_out and "empty" not in left_out
        assert "/data starts empty" in folder_note


def test_a_file_that_is_left_out_is_never_opened(build, folder, tmp_path, monkeypatch):
    (folder / ".env").write_text("SECRET=1")
    (tmp_path / "private.conf").write_text("x")
    (folder / "link.conf").symlink_to(tmp_path / "private.conf")
    (folder / "big.db").write_bytes(b"x" * (1024 * 1024 + 1))

    def refuse(file, *args, **options):
        raise AssertionError(f"opened {file}")

    names = (".env", "link.conf", "big.db")
    with monkeypatch.context() as patch:
        for module, name in ((builtins, "open"), (io, "open"), (os, "open")):
            patch.setattr(module, name, refuse)
        found = [build({"volumes": [bind(folder / name)]}) for name in names]
    for sandbox in found:
        assert_left_out(sandbox)


def test_a_link_to_a_folder_outside_becomes_an_empty_volume(build, folder, tmp_path):
    (tmp_path / "photos").mkdir()
    (folder / "photos").symlink_to(tmp_path / "photos")
    assert_replaced_by_an_empty_volume(build({"volumes": [bind(folder / "photos")]}))


def test_a_source_that_we_can_not_look_at_becomes_an_empty_volume(build, monkeypatch, tmp_path):
    # Then we don't know if it is a file.
    (tmp_path / "private.conf").write_text("x")

    def refuse(path, *args, **options):
        raise PermissionError(13, "Permission denied")

    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", refuse)
        sandbox = build({"volumes": [bind(tmp_path / "private.conf")]})
    assert_replaced_by_an_empty_volume(sandbox)


ENV_FILES = [".env", ".env.local", "prod.env", ".envrc", ".env-prod", ".env_live", "env", ".ENV"]


@pytest.mark.parametrize("name", ENV_FILES)
def test_env_files_are_never_copied(build, folder, name):
    (folder / name).write_text("SECRET=1")
    assert_left_out(build({"volumes": [bind(folder / name)]}))


@pytest.mark.parametrize("name", ["env.js", "environment.yml", "envoy.yaml", "myenv"])
def test_a_file_that_only_looks_like_an_env_file_is_copied(build, folder, name):
    (folder / name).write_text("x")
    assert len(build({"volumes": [bind(folder / name)]}).copies) == 1


@pytest.mark.parametrize(
    "name",
    [
        *(".ssh/id_ed25519", ".gnupg/a/key", ".aws/credentials", ".kube/config", ".git/config"),
        *(".netrc", ".pgpass", ".npmrc", ".pypirc", ".git-credentials", "conf/.docker/config.json"),
    ],
)
def test_a_private_file_is_never_copied(build, folder, name):
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("private")
    sandbox = build({"volumes": [bind(folder / name)]})
    assert_left_out(sandbox)
    assert "is often private" in change(sandbox, "volumes").what
    # A link from or to it doesn't help.
    (folder / "app.conf").symlink_to(name)
    assert_left_out(build({"volumes": [bind(folder / "app.conf")]}))


def test_a_private_link_to_a_folder_is_private_too(build, folder):
    (folder / "vault").mkdir()
    (folder / "vault" / "key").write_text("private")
    (folder / ".ssh").symlink_to("vault")
    assert_left_out(build({"volumes": [bind(folder / ".ssh" / "key")]}))


HIDDEN = [".docker/nginx/default.conf", ".config/app.yml", ".htaccess", "web/.docker/php.ini"]


@pytest.mark.parametrize("name", [*HIDDEN, "docker/config.json", ".docker/config.json/a"])
@pytest.mark.parametrize("home", ["", "/", "/bin", "/nonexistent", "{folder}/..", "{folder}-2"])
def test_hidden_settings_of_a_project_are_copied(build, folder, monkeypatch, home, name):
    # Also in a folder of a home folder. And system users can have any folder as their home.
    user = SimpleNamespace(pw_dir=home.format(folder=folder))
    monkeypatch.setattr(pwd, "getpwall", lambda: [user])
    monkeypatch.setenv("HOME", str(folder.parent))
    monkeypatch.chdir(folder)
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("fine")
    assert len(build({"volumes": [bind(folder / name)]}).copies) == 1


@pytest.mark.parametrize("name", HIDDEN)
@pytest.mark.parametrize("home", [".", "me", "people/me"])
@pytest.mark.parametrize("known_by", ["HOME", "the list of users", "a link"])
def test_nothing_hidden_is_copied_from_a_home_folder(
    build, folder, monkeypatch, tmp_path, known_by, home, name
):
    # Programs keep passwords there in files that nobody can list, such as in `.config`.
    place = folder / home
    if known_by == "a link":
        place = tmp_path / "link"
        place.symlink_to(folder / home)
    monkeypatch.setenv("HOME", str(place if known_by == "HOME" else tmp_path))
    users = [] if known_by == "HOME" else [SimpleNamespace(pw_dir=str(place))]
    monkeypatch.setattr(pwd, "getpwall", lambda: users)
    (folder / name).parent.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text("private")
    sandbox = build({"volumes": [bind(folder / name)]})
    assert_left_out(sandbox)
    assert "is often private" in change(sandbox, "volumes").what
    (folder / "app.conf").write_text("fine")
    assert len(build({"volumes": [bind(folder / "app.conf")]}).copies) == 1


def test_two_slashes_in_front_of_the_compose_folder_change_nothing(folder, tmp_path):
    (folder / "vault").mkdir()
    (folder / "vault" / "key").write_text("private")
    (folder / ".ssh").symlink_to("vault")
    project = {"services": {"web": {"image": "a", "volumes": [bind(folder / ".ssh" / "key")]}}}
    place = Path(f"/{folder}")
    found = build_sandbox(project, compose_dir=place, run_id=RUN, run_dir=tmp_path / "run")
    assert_left_out(found)


def test_a_dot_above_the_compose_folder_does_not_count(tmp_path):
    # Such as an app in ~/.apps/wiki.
    folder = tmp_path / ".apps" / "wiki"
    (folder / "conf.d").mkdir(parents=True)
    (folder / "conf.d" / "app.v1.conf").write_text("x")
    (tmp_path / "link").symlink_to(".apps/wiki")
    for place in (folder, tmp_path / "link"):
        mount = bind(place / "conf.d" / "app.v1.conf")
        project = {"services": {"web": {"image": "a", "volumes": [mount]}}}
        found = build_sandbox(project, compose_dir=place, run_id=RUN, run_dir=tmp_path / "run")
        assert len(found.copies) == 1


def test_an_env_file_behind_a_harmless_name_is_never_copied(build, folder):
    (folder / ".env").write_text("SECRET=1")
    (folder / "settings.conf").symlink_to(".env")
    assert_left_out(build({"volumes": [bind(folder / "settings.conf")]}))


def test_a_file_listed_in_env_file_is_never_copied(build, folder):
    (folder / "settings").write_text("SECRET=1")
    sandbox = build(
        {"volumes": [bind(folder / "settings")]},
        others={"job": {"image": "j", "env_file": [{"path": str(folder / "settings")}]}},
    )
    assert_left_out(sandbox)


@pytest.mark.parametrize(
    "mount",
    [
        bind("/var/run/docker.sock", "/var/run/docker.sock"),
        bind("/run/docker.sock", "/tmp/d"),
        bind("/run/user/1000/podman/podman.sock", "/var/run/docker.sock"),
    ],
)
def test_the_docker_socket_is_dropped_and_flagged(build, mount):
    sandbox = build({"volumes": [mount]})
    assert "volumes" not in web(sandbox)
    assert change(sandbox, "docker.sock").host_power


def test_dollar_signs_in_paths_are_handled(build, folder):
    # Compose writes $ as $$ in its output, so the real name has to be restored to find the file.
    (folder / "a$b.conf").write_text("x")
    sandbox = build({"volumes": [bind(folder / "a$$b.conf")]})
    assert sandbox.copies[0].source == folder / "a$b.conf"
    source = web(sandbox)["volumes"][0]["source"]
    assert source.replace("$$", "$") == str(sandbox.copies[0].target)


# --- Environment ------------------------------------------------------------


def test_variables_without_a_value_are_left_out(build):
    # Otherwise Compose would fill them from the environment of the person running the tool.
    assert web(build({"environment": {"A": None, "B": ""}}))["environment"] == {"B": ""}


def test_test_values_go_to_services_with_an_env_file_only(build):
    sandbox = build(
        {"env_file": [{"path": "/x/app.env"}], "environment": {"A": "from compose"}},
        others={"db": {"image": "db"}},
        test_env={"A": "test", "B": "test"},
    )
    assert web(sandbox)["environment"] == {"A": "from compose", "B": "test"}
    assert "environment" not in sandbox.compose["services"]["db"]
    assert "/x/app.env" in change(sandbox, "env_file").what


def test_replacements_are_used_literally(build):
    sandbox = build(
        {"environment": {"APP_URL": "https://cloud.example.com"}},
        replacements={("web", "APP_URL"): "http://127.0.0.1:1/$x"},
    )
    assert web(sandbox)["environment"] == {"APP_URL": "http://127.0.0.1:1/$$x"}


def test_env_file_paths(folder):
    project = {
        "services": {
            "a": {"env_file": [{"path": "/x/a.env"}, {"path": "/x/b.env", "required": False}]},
            "b": {"image": "b"},
        }
    }
    assert env_file_paths(project) == {"a": ["/x/a.env", "/x/b.env"]}


def addresses(environment, **other):
    project = {
        "services": {
            "web": {"image": "a", "container_name": "my.web", "environment": environment},
            "db": {"image": "b"},
        }
    }
    return {a.key: a.suggestion for a in find_real_addresses(project, "127.0.0.1:4000")}


@pytest.mark.parametrize(
    ("key", "value", "suggestion"),
    [
        ("APP_URL", "https://cloud.example.com", "http://127.0.0.1:4000"),
        ("APP_URL", "https://cloud.example.com:8443/sub", "http://127.0.0.1:4000/sub"),
        ("ANYTHING", "https://user:pw@example.com/a", "http://127.0.0.1:4000/a"),
        ("ANYTHING", "http://192.168.1.5:8080", "http://127.0.0.1:4000"),
        ("ANYTHING", "http://nas.local", "http://127.0.0.1:4000"),
        ("WS", "wss://example.com/ws", "ws://127.0.0.1:4000/ws"),
        ("DOMAIN", "cloud.example.com", "127.0.0.1"),
        ("TRUSTED_DOMAINS", "localhost,cloud.example.com", "localhost,127.0.0.1"),
        ("OVERWRITEHOST", "cloud.example.com:8443", "127.0.0.1:4000"),
        ("ANYTHING", "192.168.1.5", "127.0.0.1"),
        ("URLS", "https://a.example.com https://b.example.com", None),
    ],
)
def test_addresses_of_the_real_app_are_found(key, value, suggestion):
    if suggestion is None:
        suggestion = "http://127.0.0.1:4000 http://127.0.0.1:4000"
    assert addresses({key: value}) == {key: suggestion}


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("DB_URL", "postgres://user:pw@db:5432/app"),
        ("SELF_URL", "http://my.web:80"),
        ("HOST", "0.0.0.0"),
        ("APP_URL", "http://localhost:3000"),
        ("APP_URL", "http://127.0.0.1:3000"),
        ("SETTINGS_MODULE", "app.settings"),
        ("CONFIG", "app.conf"),
        ("VERSION", "1.2.3"),
        ("TRUSTED_PROXIES", "172.16.0.0/12"),
        ("DB_HOST", "db"),
        ("EMPTY", None),
    ],
)
def test_values_that_are_not_real_addresses_are_ignored(key, value):
    assert addresses({key: value}) == {}


def test_in_your_own_browser_the_address_on_localhost_is_replaced_too():
    # There it can be the real app. Another port can be another part of the app.
    environment = {
        "APP_URL": "http://localhost:3000/sub",
        "PLAIN": "http://127.0.0.1",
        "API": "http://localhost:9000",
        "DB": "postgres://localhost:3000/app",
    }
    project = {"services": {"web": {"image": "a", "environment": environment}}}
    found = find_real_addresses(project, "127.0.0.1:4000", own_ports=[3000, 80])
    assert {a.key: a.suggestion for a in found} == {
        "APP_URL": "http://127.0.0.1:4000/sub",
        "PLAIN": "http://127.0.0.1:4000",
    }


def test_in_your_own_browser_an_https_address_on_localhost_is_replaced_too():
    environment = {
        "APP_URL": "https://localhost:8443/sub",
        "LIVE": "wss://localhost:8443/live",
        "OTHER": "https://localhost:9000",
    }
    project = {"services": {"web": {"image": "a", "environment": environment}}}
    found = find_real_addresses(project, "127.0.0.1:4000", own_ports=[8443])
    # Our own address stays on http, because the proxy does the HTTPS.
    assert {a.key: a.suggestion for a in found} == {
        "APP_URL": "http://127.0.0.1:4000/sub",
        "LIVE": "ws://127.0.0.1:4000/live",
    }
    # The automatic browser can use that address, so there it stays.
    assert find_real_addresses(project, "127.0.0.1:4000") == []


def test_an_app_can_use_its_published_port_or_the_one_inside():
    ports = [
        {"target": 8000, "protocol": "tcp", "published": "3000"},
        {"target": 8000, "protocol": "tcp", "published": "3001"},
        {"target": 8000, "protocol": "udp", "published": "3002"},
        {"target": 9000, "protocol": "tcp", "published": "9000"},
        {"target": 8000, "protocol": "tcp"},
    ]
    project = {"services": {"web": {"image": "a", "ports": ports}, "db": {"image": "b"}}}
    assert own_ports(project, ("web", 8000)) == [3000, 3001, 8000]
    assert own_ports(project, ("db", 80)) == [80]


def test_every_published_port_leads_to_its_own_container():
    def ports(*pairs):
        return [{"published": out, "target": inside, "protocol": "tcp"} for out, inside in pairs]

    project = {
        "services": {
            "web": {"image": "a", "ports": ports(("3000", 8000), ("3001", 9000))},
            "api": {"image": "b", "ports": ports(("8000", 8000), ("80", 8001))},
            "db": {"image": "c", "ports": ports(("5000", 5432))},
            "other": {"image": "d", "ports": [*ports(("8000", 1)), {"target": 7000}]},
        }
    }
    entry = ("web", 8000)
    # Port 8000 inside `web` is another one than port 8000 on the computer.
    assert own_ports(project, entry) == [3000]
    # A database is not for a browser.
    parts = {80: ("api", 8001), 3001: ("web", 9000), 8000: ("api", 8000)}
    assert other_ports(project, entry) == parts
    places = local_places(project, entry)
    assert places["localhost:3000"] == places["127.0.0.1:3000"] == entry
    assert places["localhost:8000"] == ("api", 8000)
    assert places["localhost"] == ("api", 8001)
    assert published_ports(project) == {80, 3000, 3001, 5000, 8000}
    assert len(places) == 8


def published(*pairs):
    return {"ports": [{"published": str(out), "target": inside} for out, inside in pairs]}


@pytest.mark.parametrize("https", [443, 8443])
def test_https_next_to_http_in_one_container_is_not_another_part(https):
    # Those are the same pages twice.
    project = project_with(web=published((80, 80), (https, https)), db=published((5432, 5432)))
    assert entry_candidates(project) == [("web", 80)]
    assert other_ports(project, ("web", 80)) == {}
    # It is still a port that we didn't test.
    assert f"web on port {https}" in untested_ports(project, ("web", 80))


def test_a_container_that_only_has_https_is_another_part():
    project = project_with(web=published((3000, 3000)), admin=published((9443, 8443)))
    assert other_ports(project, ("web", 3000)) == {9443: ("admin", 8443)}
    # Either of them can be the app, so only the user can tell.
    assert entry_candidates(project) == [("web", 3000), ("admin", 8443)]


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        *(
            ("http://notes:8000/a", True),
            ("http://notes./a", True),
            ("http://notes.:8000/a", True),
            ("http://notes../a", True),
            ("http://.notes/a", True),
            ("http://172.18.0.3/a", True),
            ("http://172.18.0.3./a", True),
            ("http://127.1./a", True),
            ("http://[fd00::3]/a", True),
            ("http://[::ffff:172.18.0.3]/a", True),
            ("http://[::ffff:172.18.0.3]:8000/a", True),
            ("http://[64:ff9b::172.18.0.3]/a", True),
            ("http://[fe80::1%25eth0.1]/a", True),
            ("http://localhost./a", True),
            ("http://api.localhost./a", True),
        ),
        *(
            ("https://cloud.example.com/a", False),
            ("https://cloud.example.com./a", False),
            ("http://cloud.example.com:8000/a", False),
        ),
    ],
)
def test_a_name_with_a_dot_can_be_public(address, expected):
    assert only_docker_knows(address) == expected


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("::1", True),
        ("[::1]", True),
        ("fd00::3", True),
        ("[::ffff:172.18.0.3]", True),
        ("::ffff:172.18.0.3", True),
        ("fe80::1%25eth0.1", True),
        ("172.18.0.3.", True),
        ("127.1.", True),
        ("localhost.", True),
        ("notes.", False),
        ("cloud.example.com.", False),
        ("", False),
        (".", False),
    ],
)
def test_ipv6_and_trailing_dots_in_addresses(name, expected):
    assert is_an_address(name) == expected


def test_an_app_on_https_is_not_passed_over_for_the_page_of_another_service():
    # Without the question, the report would be about the page of the database.
    project = project_with(web=published((443, 443)), dbadmin=published((8080, 8080)))
    assert entry_candidates(project) == [("web", 443), ("dbadmin", 8080)]
    assert entry_candidates(project, service="web") == [("web", 443)]
    assert entry_candidates(project_with(web=published((443, 443)))) == [("web", 443)]


def test_an_https_address_without_a_port_leads_to_port_443():
    admin = ("admin", 443)
    project = project_with(web=published((3000, 3000)), admin=published((443, 443)))
    places = local_places(project, ("web", 3000))
    assert places["localhost"] == places["localhost:443"] == places["127.0.0.1"] == admin
    # With http it is port 80, so that one goes first.
    project = project_with(web=published((80, 80)), admin=published((443, 443)))
    places = local_places(project, ("web", 80))
    assert places["localhost"] == ("web", 80)
    assert places["localhost:443"] == admin
    # Unless port 80 is only there to send people to the part that we open.
    project = project_with(web=published((80, 80), (443, 443)))
    assert local_places(project, ("web", 443))["localhost"] == ("web", 443)


@pytest.mark.parametrize(
    ("text", "address"),
    [
        ('<script src="http://localhost:3000/app.js">', "localhost:3000"),
        ("http://127.0.0.1:3000", "127.0.0.1:3000"),
        ('<img src="//localhost:3000/logo.png">', "localhost:3000"),
        ('{"url":"http:\\/\\/localhost:3000\\/"}', "localhost:3000"),
        ("WS_URL=ws://LOCALHOST:3000/ws", "localhost:3000"),
        ("http://localhost/", "localhost"),
        # The port in front is the one that people open.
        ("http://localhost:8000 http://localhost:3000", "localhost:3000"),
        # Another part of the app, or something else.
        ("http://localhost:5000", None),
        ("http://localhost:30001", None),
        ("http://localhost:3000.example.com", None),
        ("http://localhost.example.com:3000", None),
        ("http://my-localhost:3000", None),
        ("listening on localhost:3000", None),
        # This app only speaks plain HTTP.
        ("https://localhost:3000", None),
        ("https:\\/\\/localhost:3000", None),
    ],
)
def test_the_address_that_an_app_uses_for_itself_is_found(text, address):
    assert local_address(text, [3000, 80, 8000]) == address


@pytest.mark.parametrize(
    ("text", "address"),
    [
        ("https://localhost:8443/app.js", "localhost:8443"),
        ("https:\\/\\/127.0.0.1:8443\\/", "127.0.0.1:8443"),
        ("wss://localhost:8443/live", "localhost:8443"),
        ("http://localhost:8443", "localhost:8443"),
        # Browsers leave out port 443, so the app never sees it either.
        ("https://localhost/", "localhost"),
        ("https://localhost:443/", "localhost"),
        ("http://localhost:443/", "localhost:443"),
        ("http://localhost/", None),
        ("https://localhost:9000", None),
        ("https://localhost:8443.example.com", None),
        ("https://localhost.example.com:8443", None),
    ],
)
def test_an_app_that_speaks_https_can_have_an_https_address(text, address):
    assert local_address(text, [8443, 443], https=True) == address


# --- Which service to open --------------------------------------------------


def port(target, protocol="tcp"):
    return {"target": target, "protocol": protocol, "published": "1"}


def project_with(**services):
    return {"services": {n: {"image": "a", **s} for n, s in services.items()}}


def test_one_published_port_is_the_entry():
    project = project_with(web={"ports": [port(80)]}, db={"expose": ["5432"]})
    assert entry_candidates(project) == [("web", 80)]


def test_every_other_published_port_is_listed_as_not_tested():
    project = project_with(
        web={"ports": [port(80), port(80), port(9000), port(53), port(53, "udp")]},
        db={"ports": [port(5432)], "expose": ["8080"]},
        cache={},
    )
    # Also the ones a browser can't open: a database that is open to the network matters too.
    assert untested_ports(project, ("web", 80)) == [
        "web on port 9000",
        "web on port 53",
        "web on port 53/udp",
        "db on port 5432",
    ]
    # Another part that the pages used is tested too.
    assert "web on port 9000" not in untested_ports(project, ("web", 80), ("web", 9000))


def test_the_same_port_of_another_service_is_not_tested():
    project = project_with(web={"ports": [port(80)]}, admin={"ports": [port(80)]})
    assert untested_ports(project, ("web", 80)) == ["admin on port 80"]


def test_several_ports_are_all_offered():
    project = project_with(web={"ports": [port(80), port(8080), port(53, "udp")]})
    assert entry_candidates(project) == [("web", 80), ("web", 8080)]


def test_ports_that_are_not_a_website_are_left_out():
    project = project_with(
        web={"ports": [port(443), port(3000), port(22)]}, db={"ports": [port(5432)]}
    )
    assert entry_candidates(project) == [("web", 3000)]


def test_a_strange_port_is_still_offered_if_it_is_the_only_one():
    assert entry_candidates(project_with(web={"ports": [port(443)]})) == [("web", 443)]
    assert entry_candidates(project_with(web={}), port=443) == [("web", 443)]


def test_a_database_next_to_an_app_that_only_has_https_is_not_a_question():
    project = project_with(web={"ports": [port(8443)]}, db={"ports": [port(5432)]})
    assert entry_candidates(project) == [("web", 8443)]


def test_the_same_port_published_twice_is_one_candidate():
    project = project_with(web={"ports": [port(80), port(80)]})
    assert entry_candidates(project) == [("web", 80)]


def test_expose_is_used_when_nothing_is_published():
    project = project_with(web={"expose": ["3000-3001", "53/udp"]})
    assert entry_candidates(project) == [("web", 3000), ("web", 3001)]


def test_options_choose_the_entry():
    project = project_with(web={"ports": [port(80)]}, api={"ports": [port(81), port(82)]})
    assert entry_candidates(project, service="web") == [("web", 80)]
    assert entry_candidates(project, port=82) == [("api", 82)]
    assert entry_candidates(project, service="web", port=9) == [("web", 9)]


def test_an_unlisted_port_could_belong_to_any_service():
    project = project_with(web={}, api={})
    assert entry_candidates(project, port=9) == [("web", 9), ("api", 9)]


def test_an_unknown_service_is_an_error():
    with pytest.raises(ComposeError, match="nope"):
        entry_candidates(project_with(web={}), service="nope")


# --- Proxy ------------------------------------------------------------------


def with_proxy(sandbox, tmp_path):
    return add_proxy(
        sandbox.compose,
        run_id=RUN,
        addon=tmp_path / "addon.py",
        recordings=tmp_path / "recordings",
        user="1234:1234",
        canary="unlatched-0a1b2c3d",
        entry=("web", 80),
        port=4000,
    )


def test_only_the_proxy_has_a_published_port(build, tmp_path):
    compose = with_proxy(build(), tmp_path)
    published = {n: s["ports"] for n, s in compose["services"].items() if "ports" in s}
    assert published == {"unlatched-proxy": ["127.0.0.1:4000:8080"]}
    assert set(compose["services"]["web"]["networks"]) == {"app"}
    assert compose["networks"]["outside"]["labels"] == {LABEL: RUN}


def test_the_network_with_the_port_has_no_internet(build, tmp_path):
    options = with_proxy(build(), tmp_path)["networks"]["outside"]["driver_opts"]
    assert options == {"com.docker.network.bridge.enable_ip_masquerade": "false"}


def test_the_proxy_service(build, tmp_path):
    proxy = with_proxy(build(), tmp_path)["services"]["unlatched-proxy"]
    assert set(proxy["networks"]) == {"app", "outside"}
    assert "@sha256:" in proxy["image"]
    # It writes the recordings as the person who runs unlatched, into a folder only they can open.
    assert proxy["user"] == "1234:1234"
    assert {v["source"]: v.get("read_only", False) for v in proxy["volumes"]} == {
        str(tmp_path / "addon.py"): True,
        str(tmp_path / "recordings"): False,
    }


def test_only_the_proxy_can_see_the_recordings(build, tmp_path):
    compose = with_proxy(build(), tmp_path)
    assert "recordings" not in json.dumps(compose["services"]["web"])


@pytest.mark.parametrize("name", ["unlatched-proxy", "unlatched-dns"])
def test_a_service_with_the_name_of_one_of_ours_is_refused(build, tmp_path, name):
    with pytest.raises(ComposeError, match=name):
        with_dns(with_proxy(build(others={name: {"image": "x"}}), tmp_path), tmp_path)


# --- DNS server -------------------------------------------------------------


def with_dns(compose, tmp_path):
    return add_dns(
        compose,
        run_id=RUN,
        script=tmp_path / "lookups.py",
        notes=tmp_path / "lookups",
        user="1234:1234",
    )


def test_the_dns_server_has_no_way_out(build, tmp_path):
    dns = with_dns(with_proxy(build(), tmp_path), tmp_path)["services"]["unlatched-dns"]
    # The proxy is also on a normal network. This one never is, or names could reach the internet.
    assert set(dns["networks"]) == {"app"}
    assert "ports" not in dns
    assert dns["cap_drop"] == ["ALL"]
    assert dns["labels"] == {LABEL: RUN}
    assert dns["user"] == "1234:1234"
    assert "@sha256:" in dns["image"]
    assert {v["source"]: v.get("read_only", False) for v in dns["volumes"]} == {
        str(tmp_path / "lookups.py"): True,
        str(tmp_path / "lookups"): False,
    }


def test_every_other_container_uses_our_dns_server(build, tmp_path):
    compose = with_dns(with_proxy(build(others={"db": {"image": "x"}}), tmp_path), tmp_path)
    services = use_dns(compose, ip_interface("172.18.0.2/16"), "s3cret")["services"]
    asks = {name: service.get("dns") for name, service in services.items()}
    # Also the proxy. It is on a normal network too, so any other DNS server could know the live
    # app of the user, and that can have the same name as the one in the sandbox.
    assert asks == {
        "web": ["172.18.0.2"],
        "db": ["172.18.0.2"],
        "unlatched-proxy": ["172.18.0.2"],
        "unlatched-dns": None,
    }
    assert services["unlatched-proxy"]["dns_search"] == ["."]


GB = 1024**3


@pytest.mark.parametrize("memory", [2 * GB, 16 * GB])
def test_no_container_can_use_up_this_computer(build, tmp_path, memory):
    compose = with_dns(with_proxy(build(others={"db": {"image": "x"}}), tmp_path), tmp_path)
    services = add_limits(compose, memory)["services"]
    assert set(services) == set(compose["services"])
    for service in services.values():
        assert 0 < service["mem_limit"] < memory
        assert service["pids_limit"] >= 4096  # some databases don't start with less
        # If the memory is full, Linux stops the sandbox and not a program of the user.
        assert service["oom_score_adj"] == 1000
        # Also if Docker normally sends logs somewhere else. The user can read these.
        assert service["logging"]["driver"] == "json-file"
        assert service["logging"]["options"]["max-size"]
    # A heavy app has to fit.
    assert services["web"]["mem_limit"] == services["db"]["mem_limit"] >= memory * 0.7
    # The proxy keeps an upload in its memory.
    assert services["unlatched-proxy"]["mem_limit"] == min(2 * GB, services["web"]["mem_limit"])


def test_our_own_containers_have_as_little_power_as_possible(build, tmp_path):
    services = with_dns(with_proxy(build(), tmp_path), tmp_path)["services"]
    for name in ("unlatched-proxy", "unlatched-dns"):
        assert services[name]["cap_drop"] == ["ALL"]
        assert services[name]["security_opt"] == ["no-new-privileges:true"]


def test_the_proxy_knows_the_network_of_the_app(build, tmp_path):
    compose = with_dns(with_proxy(build(), tmp_path), tmp_path)
    proxy = use_dns(compose, ip_interface("172.18.0.2/16"), "s3cret")["services"]["unlatched-proxy"]
    assert proxy["environment"]["UNLATCHED_NETWORK"] == "172.18.0.0/16"
    assert proxy["environment"]["UNLATCHED_SECRET"] == "s3cret"
    assert "s3cret" not in str(
        {
            **use_dns(compose, ip_interface("172.18.0.2/16"), "s3cret")["services"],
            "unlatched-proxy": None,
        }
    )
    assert proxy["environment"]["UNLATCHED_UPSTREAM"] == "web:80"
    # Otherwise it connects by name, before we could look at the address.
    assert "connection_strategy=lazy" in proxy["command"]


@pytest.mark.parametrize(
    "name",
    [
        *("172.17.0.1", "172.17.0.1.", "127.1", "127.1.", "2886795265", "0xac110001"),
        *("0254.021.0.1", "10.1.2", "1"),
        *("localhost", "localhost.", "LocalHost", "app.localhost", "app.localhost."),
    ],
)
def test_a_service_that_is_named_after_an_address_is_refused(build, name):
    with pytest.raises(ComposeError, match=f"`{re.escape(name)}`.*address"):
        build(others={name: {"image": "x"}})


OUR_NAMES = [
    *("unlatched-proxy", "unlatched-dns", "Unlatched-Proxy"),
    "unlatched-0a1b2c3d4e5f-browser",  # the run in it is a new one every time
]


@pytest.mark.parametrize(
    "setting",
    [
        {"security_opt": ["seccomp:unconfined"]},
        {"security_opt": ["apparmor=unconfined"]},
        {"security_opt": ["label:disable"]},
        {"security_opt": ["systempaths=unconfined"]},
        {"userns_mode": "host"},
        {"uts": "host"},
        {"cgroup": "host"},
        {"device_cgroup_rules": ["c 1:3 mr"]},
        {"use_api_socket": True},
    ],
)
def test_every_setting_with_power_over_this_machine_is_named(build, setting):
    [key] = setting
    sandbox = build(setting)
    assert change(sandbox, key).host_power
    assert key not in web(sandbox)


def test_a_setting_that_takes_power_away_is_not_called_power(build):
    sandbox = build({"security_opt": ["no-new-privileges:true"], "cgroup": "private"})
    assert not any(c.host_power for c in sandbox.changes)


def test_the_image_of_every_service_is_shown(build):
    # An image is downloaded from wherever its name says, so the user has to see it first.
    sandbox = build({"image": "registry.example.com/web:1"}, others={"db": {"image": "db:16"}})
    images = {c.service: c.what for c in sandbox.changes if c.key == "image"}
    assert "registry.example.com/web:1" in images["web"]
    assert "db:16" in images["db"]
    assert not any(c.warning or c.host_power for c in sandbox.changes if c.key == "image")


STRANGE_TEXT = "/data\n\nNothing else is different.\x1b[2J\u2028more\x85end\rx"


def test_a_text_from_the_file_can_not_add_lines_to_the_list(folder, build):
    sandbox = build(
        {
            "image": f"x{STRANGE_TEXT}",
            "container_name": "a",
            "volumes": [bind(STRANGE_TEXT, STRANGE_TEXT), {"type": "volume", "target": "/x\ny"}],
            "env_file": [{"path": f"/a{STRANGE_TEXT}"}],
            "x\ny": {"a": 1},
        }
    )
    for each in sandbox.changes:
        for text in (each.service, each.key, each.what):
            assert text.isprintable(), text
    project = {"services": {"web": {"environment": {"APP_URL": "https://a.example.com\nx"}}}}
    [address] = find_real_addresses(project, "127.0.0.1:4000")
    assert address.value.isprintable()
    # What we put in its place still has to work.
    assert address.suggestion == "http://127.0.0.1:4000\nx"


@pytest.mark.parametrize("name", OUR_NAMES)
def test_the_app_can_not_have_the_name_of_our_own_containers(build, name):
    # The browser finds our proxy by its name. If the app answers to it too, we record nothing.
    aliases = {"networks": {"backend": {"aliases": ["fine", name]}}}
    with pytest.raises(ComposeError, match=f"`{name}`.*`other`"):
        build(others={"other": {"image": "x", **aliases}})
    with pytest.raises(ComposeError, match=f"`{name}`.*`other`"):
        build(others={"other": {"image": "x", "container_name": name}})
    with pytest.raises(ComposeError, match=f"`{name}`"):
        build(others={name: {"image": "x"}})


def test_docker_gives_the_app_no_other_names(build):
    # A container also answers to its hostname.
    names = {"hostname": "unlatched-proxy", "domainname": "x", "links": ["db:unlatched-proxy"]}
    assert not set(names) & set(web(build(names)))


@pytest.mark.parametrize("name", ["unlatched", "my-unlatched-proxy", "unlatched-demo"])
def test_a_name_that_only_looks_like_ours_is_fine(build, name):
    assert build({"container_name": name})


@pytest.mark.parametrize("name", ["web1", "1st", "a.b.c.d", "172-17-0-1", "1.2.3.4.5", "local"])
def test_a_service_with_a_number_in_its_name_is_fine(build, name):
    assert name in build(others={name: {"image": "x"}}).compose["services"]
