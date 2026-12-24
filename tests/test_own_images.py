"""Testing apps that the user built themselves with `docker compose build`."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from conftest import start

from unlatched import sandbox
from unlatched.compose import ComposeError, build_sandbox
from unlatched.sandbox import SandboxError

HOMEMADE = Path(__file__).parent / "apps" / "homemade" / "docker-compose.yml"
WEB_ID = "sha256:" + "1" * 64
NEW_ID = "sha256:" + "2" * 64


def completed(stdout="", stderr="", returncode=0):
    return SimpleNamespace(stdout=stdout, stderr=stderr, returncode=returncode)


def fake_docker(monkeypatch, *, project, local_images=None, pull_fails=False, home=None):
    """Replace `_run` so `parse_compose` and image helpers work without Docker."""
    if home is not None:
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("USERPROFILE", str(home))
    local_images = local_images or {}
    calls = []

    def run(args, *, env=None, show=False):
        calls.append(args)
        if args[:2] == ["docker", "compose"] and "config" in args:
            if "--variables" in args:
                return completed("{}")
            return completed(json.dumps(project))
        if args[:3] == ["docker", "image", "inspect"]:
            name = args[3]
            if name in local_images:
                return completed(json.dumps([local_images[name]]))
            return completed(stderr=f"No such image: {name}", returncode=1)
        if args[:2] == ["docker", "pull"]:
            return completed(returncode=1 if pull_fails else 0)
        raise AssertionError(f"unexpected command: {args}")

    monkeypatch.setattr(sandbox, "_run", run)
    return calls


def compose_file(tmp_path, name="app"):
    folder = tmp_path / name
    folder.mkdir()
    path = folder / "docker-compose.yml"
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
    assert not any(args[:2] == ["docker", "pull"] for args in calls)
    built = build_sandbox(
        parsed.project, compose_dir=path.parent, run_id="0123456789ab", run_dir=tmp_path / "run"
    )
    assert built.compose["services"]["web"]["image"] == WEB_ID
    assert "build" not in built.compose["services"]["web"]
    [build_change] = [c for c in built.changes if c.key == "build"]
    assert "2026-12-24" in build_change.what


def test_without_a_local_image_stops_with_build_command_and_never_pulls(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "myapp")
    project = {"name": "myapp", "services": {"web": {"build": {"context": str(path.parent)}}}}
    calls = fake_docker(monkeypatch, project=project, local_images={}, home=tmp_path)

    with pytest.raises(ComposeError) as error:
        sandbox.parse_compose(path)

    message = str(error.value)
    assert "web" in message
    assert "myapp-web" in message
    assert "docker compose build" in message
    assert "docker compose -p myapp build" in message
    assert str(path.parent) in message
    assert not any(args[:2] == ["docker", "pull"] for args in calls)


def test_top_level_project_name_is_used_for_the_image_name(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "foldername")
    project = {"name": "customname", "services": {"web": {"build": {"context": str(path.parent)}}}}
    images = {"customname-web": {"Id": WEB_ID, "Created": "2026-12-20T08:00:00Z"}}
    calls = fake_docker(monkeypatch, project=project, local_images=images, home=tmp_path)

    parsed = sandbox.parse_compose(path)

    assert parsed.project["services"]["web"]["image"] == WEB_ID
    assert ["docker", "image", "inspect", "customname-web"] in calls


def test_build_together_with_image_stays_as_before(tmp_path, monkeypatch):
    path = compose_file(tmp_path, "myapp")
    project = {
        "name": "myapp",
        "services": {"web": {"image": "example/web:1", "build": {"context": str(path.parent)}}},
    }
    calls = fake_docker(monkeypatch, project=project, local_images={}, home=tmp_path)

    parsed = sandbox.parse_compose(path)

    assert parsed.project["services"]["web"]["image"] == "example/web:1"
    assert not any(args[:3] == ["docker", "image", "inspect"] for args in calls)
    built = build_sandbox(
        parsed.project, compose_dir=path.parent, run_id="0123456789ab", run_dir=tmp_path / "run"
    )
    assert built.compose["services"]["web"]["image"] == "example/web:1"
    [build_change] = [c for c in built.changes if c.key == "build"]
    assert build_change.what == "removed"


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
        parsed.project, compose_dir=path.parent, run_id="0123456789ab", run_dir=tmp_path / "run"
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


def test_failed_pull_mentions_building_it_yourself(monkeypatch):
    fake_docker(monkeypatch, project={}, local_images={}, pull_fails=True)

    with pytest.raises(SandboxError, match="Could not download.*docker compose build"):
        sandbox.pull_images(["myapp:local"])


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


# --- With Docker ------------------------------------------------------------


@pytest.mark.docker
def test_an_app_without_a_build_gives_a_clear_error():
    subprocess.run(["docker", "image", "rm", "-f", "homemade-web"], capture_output=True)
    with pytest.raises(ComposeError) as error:
        sandbox.parse_compose(HOMEMADE)
    message = str(error.value)
    assert "web" in message
    assert "homemade-web" in message
    assert "docker compose build" in message
    assert "docker compose -p homemade build" in message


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
        assert sandbox.image_digest(image_id) == image_id
        url = start(run_id, HOMEMADE)
        assert "hello from homemade" in httpx.get(url, trust_env=False).text
    finally:
        sandbox.cleanup(run_id)
        subprocess.run(["docker", "image", "rm", "-f", image], capture_output=True)
