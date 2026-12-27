"""Testing apps that the user built themselves with `docker compose build`."""

import json
import os
import shlex
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import FakePerson, start

from unlatched import run, sandbox
from unlatched.automatic import StrangerCheck
from unlatched.compose import BuiltImage, ComposeError, build_sandbox
from unlatched.replay import ListingCheck, LoggedOutCheck, LoginHeaderCheck, WellKnownCheck
from unlatched.run import Options, run_app
from unlatched.sandbox import SandboxError

HOMEMADE = Path(__file__).parent / "apps" / "homemade" / "docker-compose.yml"
WEB_ID = "sha256:" + "1" * 64
NEW_ID = "sha256:" + "2" * 64
DB_DIGEST = "sha256:" + "d" * 64


def completed(stdout="", stderr="", returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def fake_docker(
    monkeypatch, *, project, local_images=None, inspect_error=None, pull_fails=False, home=None
):
    """Replace `_run` so `parse_compose` and image helpers work without Docker."""
    if home is not None:
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
    local_images = local_images or {}
    calls = []

    def fake_run(args, *, env=None, show=False):
        calls.append(args)
        if args[:2] == ["docker", "compose"] and "config" in args:
            if "--variables" in args:
                return completed("{}")
            return completed(json.dumps(project))
        if args[:3] == ["docker", "image", "inspect"]:
            if inspect_error is not None:
                return completed(stderr=inspect_error, returncode=1)
            name = args[3]
            if name in local_images:
                return completed(json.dumps([local_images[name]]))
            return completed(
                stderr=f"Error response from daemon: No such image: {name}", returncode=1
            )
        if args[:2] == ["docker", "pull"]:
            return completed(returncode=1 if pull_fails else 0)
        if args[:2] == ["docker", "info"]:
            return completed("{}")
        if args[:2] == ["docker", "context"]:
            return completed("unix:///var/run/docker.sock")
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr(sandbox, "_run", fake_run)
    return calls


def compose_file(tmp_path, name="app", filename="docker-compose.yml"):
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / filename
    path.write_text("services:\n  web:\n    build: .\n")
    return path


# --- Without Docker ---------------------------------------------------------


def test_a_service_with_only_build_uses_the_local_image_id(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "myapp")
    project = {"name": "myapp", "services": {"web": {"build": {"context": str(path.parent)}}}}
    images = {"myapp-web": {"Id": WEB_ID, "Created": "2026-12-24T10:20:30Z"}}
    calls = fake_docker(monkeypatch, project=project, local_images=images, home=tmp_path)

    parsed = sandbox.parse_compose(path)

    assert parsed.project["services"]["web"]["image"] == WEB_ID
    assert "x-unlatched-built" not in parsed.project
    assert parsed.built == {"web": BuiltImage("myapp-web", "2026-12-24")}
    assert not any(args[:2] == ["docker", "pull"] for args in calls)
    built = build_sandbox(
        parsed.project,
        compose_dir=path.parent,
        run_id="0123456789ab",
        run_dir=tmp_path / "run",
        built=parsed.built,
    )
    assert built.compose["services"]["web"]["image"] == WEB_ID
    assert "build" not in built.compose["services"]["web"]
    [build_change] = [c for c in built.changes if c.key == "build"]
    assert "`myapp-web`" in build_change.what
    assert "2026-12-24" in build_change.what
    assert ".env" in build_change.what


BUILT_HERE = {"Identity": {"Build": [{"Ref": "x"}]}}


@pytest.mark.parametrize("more", [{}, {"build": "."}])
@pytest.mark.parametrize(
    ("found", "own"),
    [
        ({"RepoDigests": []}, True),
        ({"RepoDigests": ["wiki-web@sha256:1"], **BUILT_HERE}, True),
        ({"RepoDigests": ["wiki-web@sha256:1"], "Identity": {"Pull": [{}]}}, False),
        # Some versions of Docker give each image a digest, and don't tell where it is from.
        ({"RepoDigests": ["wiki-web@sha256:1"]}, False),
    ],
)
def test_an_image_line_with_the_name_of_an_own_image_gets_the_same_warning(
    tmp_path, monkeypatch, found, own, more
):
    # The maker of a compose file can guess this name: it is the folder and the service.
    path = compose_file(tmp_path, "myapp")
    project = {"services": {"web": {"image": "wiki-web", **more}, "db": {"image": "postgres"}}}
    images = {"wiki-web": {"Id": WEB_ID, "Created": "2026-12-24T10:20:30Z", **found}}
    fake_docker(monkeypatch, project=project, local_images=images, home=tmp_path)
    person = FakePerson(agree=False)
    with pytest.raises(KeyboardInterrupt):
        run_app(path, person)
    assert ("the image `wiki-web` that you built on 2026-12-24" in person.screen) == own
    assert ("maybe also your .env" in person.screen) == own
    assert ("image: wiki-web, downloaded if it is not" in person.screen) != own
    assert "image: postgres, downloaded if it is not" in person.screen


def test_a_service_from_another_program_has_no_image(tmp_path, monkeypatch):
    # With `provider:`, Compose lets another program start it. We can't do that.
    project = {"services": {"db": {"provider": {"type": "cloud"}}, "web": {"image": "a"}}}
    fake_docker(monkeypatch, project=project, home=tmp_path)
    assert sandbox.own_images(project) == {}
    with pytest.raises(ComposeError, match="Service `db` is started by another program") as error:
        run_app(compose_file(tmp_path), FakePerson())
    assert "build" not in str(error.value)


def test_an_image_that_looks_like_an_option_is_not_given_to_docker(tmp_path, monkeypatch):
    calls = fake_docker(monkeypatch, project={})
    assert sandbox.own_images({"services": {"web": {"image": "--help"}}}) == {}
    assert not any("--help" in args for args in calls)


def test_a_docker_error_while_checking_the_image_is_not_called_missing(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "myapp")
    project = {"name": "myapp", "services": {"web": {"build": {"context": str(path.parent)}}}}
    daemon_error = "permission denied while trying to connect to the Docker daemon socket"
    fake_docker(monkeypatch, project=project, inspect_error=daemon_error, home=tmp_path)

    with pytest.raises(SandboxError, match="permission denied") as error:
        sandbox.parse_compose(path)
    assert "build" not in str(error.value)


@pytest.mark.parametrize(
    ("folder", "filename", "project_name"),
    [
        ("myapp", "docker-compose.yml", "myapp"),
        ("myapp", "compose.prod.yml", "myapp"),
        ("my app", "compose.prod.yml", "myapp"),
    ],
    ids=["default", "other file name", "space in path"],
)
def test_without_a_local_image_gives_one_working_build_command_and_never_pulls(
    tmp_path, monkeypatch, folder, filename, project_name
):
    path = compose_file(tmp_path, folder, filename)
    project = {"name": project_name, "services": {"web": {"build": {"context": str(path.parent)}}}}
    calls = fake_docker(monkeypatch, project=project, local_images={}, home=tmp_path)

    with pytest.raises(ComposeError) as error:
        sandbox.parse_compose(path)

    message = str(error.value)
    expected = f"docker compose -f {shlex.quote(str(path.absolute()))} -p {project_name} build"
    assert "web" in message
    assert f"{project_name}-web" in message
    assert expected in message
    assert "docker compose build" not in message
    assert not any(args[:2] == ["docker", "pull"] for args in calls)


def test_top_level_project_name_is_used_for_the_image_name(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "foldername")
    project = {"name": "customname", "services": {"web": {"build": {"context": str(path.parent)}}}}
    images = {"customname-web": {"Id": WEB_ID, "Created": "2026-12-20T08:00:00Z"}}
    calls = fake_docker(monkeypatch, project=project, local_images=images, home=tmp_path)

    parsed = sandbox.parse_compose(path)

    assert parsed.project["services"]["web"]["image"] == WEB_ID
    assert parsed.built == {"web": BuiltImage("customname-web", "2026-12-20")}
    assert ["docker", "image", "inspect", "customname-web"] in calls


def test_build_together_with_image_warns_without_refusing(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "myapp")
    project = {
        "name": "myapp",
        "services": {"web": {"image": "example/web:1", "build": {"context": str(path.parent)}}},
    }
    calls = fake_docker(monkeypatch, project=project, local_images={}, home=tmp_path)

    parsed = sandbox.parse_compose(path)

    assert parsed.project["services"]["web"]["image"] == "example/web:1"
    assert parsed.built == {}
    assert not any(args[:3] == ["docker", "image", "inspect"] for args in calls)
    built = build_sandbox(
        parsed.project,
        compose_dir=path.parent,
        run_id="0123456789ab",
        run_dir=tmp_path / "run",
        built=parsed.built,
    )
    assert built.compose["services"]["web"]["image"] == "example/web:1"
    assert "build" not in built.compose["services"]["web"]
    [build_change] = [c for c in built.changes if c.key == "build"]
    assert build_change.warning
    assert "`example/web:1`" in build_change.what
    assert "docker compose build" in build_change.what
    # The user sees this under the behavior warnings before confirming.
    person = FakePerson(agree=False)
    with pytest.raises(KeyboardInterrupt):
        run_app(path, person)
    assert "Can change how the app behaves:" in person.screen
    assert "`example/web:1`" in person.screen
    assert "someone else's image" in person.screen


def test_several_services_of_which_one_is_built(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "shop")
    project = {
        "name": "shop",
        "services": {
            "web": {"build": {"context": str(path.parent)}},
            "db": {"image": "postgres:16"},
        },
    }
    images = {"shop-web": {"Id": WEB_ID, "Created": "2026-12-24T12:00:00Z"}}
    fake_docker(monkeypatch, project=project, local_images=images, home=tmp_path)

    parsed = sandbox.parse_compose(path)
    built = build_sandbox(
        parsed.project,
        compose_dir=path.parent,
        run_id="0123456789ab",
        run_dir=tmp_path / "run",
        built=parsed.built,
    )

    assert built.compose["services"]["web"]["image"] == WEB_ID
    assert built.compose["services"]["db"]["image"] == "postgres:16"
    build_changes = [c for c in built.changes if c.key == "build"]
    assert [(c.service, "2026-12-24" in c.what) for c in build_changes] == [("web", True)]


def test_pull_images_uses_local_id_and_never_pulls_a_missing_id(monkeypatch):
    images = {WEB_ID: {"Id": WEB_ID, "RepoDigests": []}}
    calls = fake_docker(monkeypatch, project={}, local_images=images)

    sandbox.pull_images([WEB_ID])
    assert not any(args[:2] == ["docker", "pull"] for args in calls)

    # If the local image disappears before start, Docker must never try to pull it.
    calls.clear()
    images.clear()
    with pytest.raises(SandboxError, match="docker compose build"):
        sandbox.pull_images([WEB_ID])
    assert not any(args[:2] == ["docker", "pull"] for args in calls)


def test_failed_pull_mentions_building_only_without_a_digest(monkeypatch):
    fake_docker(monkeypatch, project={}, local_images={}, pull_fails=True)

    with pytest.raises(SandboxError, match="Could not download.*docker compose build"):
        sandbox.pull_images(["myapp:local"])

    with pytest.raises(SandboxError, match="Could not download") as error:
        sandbox.pull_images([sandbox.PROXY_IMAGE])
    assert "build" not in str(error.value)


def test_image_digest_uses_the_id_and_changes_after_a_rebuild(monkeypatch):
    images = {
        WEB_ID: {"Id": WEB_ID, "RepoDigests": []},
        NEW_ID: {"Id": NEW_ID, "RepoDigests": []},
    }
    fake_docker(monkeypatch, project={}, local_images=images)

    first = sandbox.image_digest(WEB_ID)
    second = sandbox.image_digest(NEW_ID)

    assert first == WEB_ID
    assert second == NEW_ID
    assert first != second


def test_report_shows_readable_name_while_docker_only_gets_the_id(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "shop")
    project = {
        "name": "shop",
        "services": {
            "web": {"build": {"context": str(path.parent)}, "expose": ["8000"]},
            "db": {"image": "postgres:16"},
        },
    }
    images = {
        "shop-web": {"Id": WEB_ID, "Created": "2026-12-24T12:00:00Z"},
        WEB_ID: {"Id": WEB_ID, "RepoDigests": []},
        "postgres:16": {"Id": DB_DIGEST, "RepoDigests": [f"postgres@{DB_DIGEST}"]},
    }
    fake_docker(monkeypatch, project=project, local_images=images, home=tmp_path)
    monkeypatch.setattr(os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 1000, raising=False)

    pulled, started = [], []
    monkeypatch.setattr(sandbox, "pull_images", lambda imgs, **_: pulled.extend(imgs))
    monkeypatch.setattr(sandbox, "check_isolation", lambda run_id: None)
    monkeypatch.setattr(run.Replayer, "get", lambda *args: None)  # there is no proxy
    monkeypatch.setattr(sandbox, "proxy_runs", lambda run_id: True)

    def fake_start(run_id, comp, copies):
        started.append(comp)
        sandbox.lookups_file(run_id).write_text("")

    monkeypatch.setattr(sandbox, "start", fake_start)
    monkeypatch.setattr(sandbox, "wait_until_ready", lambda *args, **kw: None)
    monkeypatch.setattr(sandbox, "app_logs", lambda *args, **kw: "")
    monkeypatch.setattr(sandbox, "app_containers", lambda run_id: [])
    monkeypatch.setattr(sandbox, "crashed_services", lambda run_id: [])
    monkeypatch.setattr(sandbox, "cleanup", lambda run_id: None)
    monkeypatch.setattr(run, "ignore_signals", lambda: None)

    visitor = SimpleNamespace(
        name="your own browser",
        own=None,
        names=set(),
        contacted=None,
        more_contacted=False,
        not_loaded=(),
        uploads_failed=False,
        used="",
        open_app=None,
        pages_left=False,
        not_reached=(),
        setup_code=SimpleNamespace(code=""),
        second_account=lambda: StrangerCheck(no_sign_up="not tested"),
        log_out=lambda: "not tested",
        come_back_as_a_stranger=lambda s: s,
    )

    def fake_get_in(self, stack):
        self.recording.start("before login")
        return visitor

    monkeypatch.setattr(run._Test, "get_in", fake_get_in)
    monkeypatch.setattr(run, "check_logged_out", lambda *args, **kw: LoggedOutCheck())
    monkeypatch.setattr(run, "check_listings", lambda *args, **kw: ListingCheck())
    monkeypatch.setattr(run, "check_well_known", lambda *args, **kw: WellKnownCheck())
    monkeypatch.setattr(run, "check_login_headers", lambda *args, **kw: LoginHeaderCheck())

    person = FakePerson()
    report = run_app(path, person, Options(manual=True))

    # The user sees the image name, build date, and .env warning before confirming.
    assert "`shop-web`" in person.screen
    assert "2026-12-24" in person.screen
    assert ".env" in person.screen
    # Docker only ever sees the image id, never the name `shop-web`.
    assert WEB_ID in pulled
    assert "shop-web" not in pulled
    assert started[0]["services"]["web"]["image"] == WEB_ID
    assert "shop-web" not in json.dumps(started[0])
    # The report shows the readable name, with the id as the digest.
    assert report.images == [
        {"service": "web", "image": "shop-web", "digest": WEB_ID},
        {"service": "db", "image": "postgres:16", "digest": DB_DIGEST},
    ]


# --- With Docker ------------------------------------------------------------


@pytest.mark.docker
def test_an_app_without_a_build_gives_a_clear_error():
    subprocess.run(["docker", "image", "rm", "-f", "homemade-web"], capture_output=True)
    with pytest.raises(ComposeError) as error:
        sandbox.parse_compose(HOMEMADE)
    message = str(error.value)
    expected = f"docker compose -f {shlex.quote(str(HOMEMADE.absolute()))} -p homemade build"
    assert "web" in message
    assert "homemade-web" in message
    assert expected in message


@pytest.mark.docker
def test_a_built_app_starts_in_the_sandbox(run_id):
    image = "homemade-web"
    try:
        subprocess.run(
            ["docker", "compose", "-f", str(HOMEMADE), "-p", "homemade", "build"],
            cwd=HOMEMADE.parent,
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        parsed = sandbox.parse_compose(HOMEMADE)
        image_id = parsed.project["services"]["web"]["image"]
        assert image_id.startswith("sha256:")
        assert parsed.built["web"].name == image
        assert sandbox.image_digest(image_id) == image_id
        url = start(run_id, HOMEMADE)
        assert "hello from homemade" in httpx.get(url, trust_env=False).text
    finally:
        sandbox.cleanup(run_id)
        subprocess.run(["docker", "image", "rm", "-f", image], capture_output=True)
