"""What people see on PyPI and GitHub must fit this version, and only we decide what is in it."""

import json
import os
import re
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml
from typer.main import get_command

from unlatched.cli import app

ROOT = Path(__file__).parents[1]
SETTINGS = tomllib.loads((ROOT / "pyproject.toml").read_text())
PROJECT = SETTINGS["project"]
WORKFLOWS = {
    path.name: yaml.safe_load(path.read_text())["jobs"]
    for path in (ROOT / ".github" / "workflows").glob("*.yml")
}
STEPS = [
    (name, step)
    for name, jobs in WORKFLOWS.items()
    for job in jobs.values()
    for step in job["steps"]
]


def test_the_changelog_starts_with_this_version():
    versions = re.findall(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(), re.M)
    assert versions[0] == PROJECT["version"]


def test_the_page_on_pypi_only_has_full_links():
    # PyPI doesn't know our files, so a link such as `docs/images/logo.svg` leads nowhere.
    page = (ROOT / PROJECT["readme"]).read_text()
    links = re.findall(r"\]\(([^)]+)\)|(?:src|href)=\"([^\"]+)\"", page)
    assert links
    assert [a or b for a, b in links if not (a or b).startswith("https://")] == []


def test_the_mcp_registry_gets_this_version_and_a_command_that_works():
    server = json.loads((ROOT / "server.json").read_text())
    [package] = server["packages"]
    assert server["version"] == package["version"] == PROJECT["version"]
    assert package["identifier"] == PROJECT["name"]
    assert [argument["value"] for argument in package["packageArguments"]] == ["mcp"]
    assert "mcp" in get_command(app).commands
    assert len(server["description"]) <= 100  # the registry refuses more
    # It looks for this on PyPI, to know that the package and the entry have the same owner.
    assert f"<!-- mcp-name: {server['name']} -->" in (ROOT / PROJECT["readme"]).read_text()


# --- Who can change what we publish -----------------------------------------


def test_every_action_has_a_fixed_version():
    used = [step["uses"] for _, step in STEPS if "uses" in step]
    assert used
    assert [action for action in used if not re.search(r"@[0-9a-f]{40}$", action)] == []


def test_uv_itself_has_a_fixed_version_everywhere():
    # The action checks the download with a list of its own. Without this version in that list, it
    # would ask a website for the checksum.
    uv = [step.get("with", {}) for _, step in STEPS if "setup-uv" in step.get("uses", "")]
    assert len({options.get("version") for options in uv}) == 1
    assert re.fullmatch(r"\d+\.\d+\.\d+", uv[0]["version"])
    assert all(options.get("require-checksums") is True for options in uv)


def test_every_tool_that_builds_the_package_is_in_our_lock_file():
    tools = SETTINGS["dependency-groups"]["build"]
    needed = SETTINGS["build-system"]["requires"]
    assert set(needed) <= set(tools)
    locked = tomllib.loads((ROOT / "uv.lock").read_text())["package"]
    packages = {package["name"]: package for package in locked}
    assert all(packages[name]["wheels"][0]["hash"].startswith("sha256:") for name in tools)
    # Someone who installs from source has other tools, and that has to keep working.
    assert not any(re.search("[=<>]", name) for name in needed)


def test_nothing_is_built_with_a_tool_that_is_not_locked():
    all_jobs = [(file, job) for file, jobs in WORKFLOWS.items() for job in jobs.values()]
    commands = [(file, "\n".join(s.get("run", "") for s in job["steps"])) for file, job in all_jobs]
    builds = [(file, text) for file, text in commands if "uv build" in text]
    assert {file for file, _ in builds} == {"release.yml", "test.yml"}
    for _, commands in builds:
        assert "uv export --locked --only-group build --no-emit-project" in commands
        for line in commands.splitlines():
            if "uv build" in line:
                assert "--build-constraints" in line
                assert "--require-hashes" in line


def test_the_package_is_made_where_nothing_else_ran():
    # `uv sync` and `uv run` build our package too, with the newest tools and not the locked ones.
    # Such a tool could change our code before the real build.
    jobs = WORKFLOWS["release.yml"]
    commands = {
        name: "\n".join(s.get("run", "") for s in job["steps"]) for name, job in jobs.items()
    }
    assert [name for name, text in commands.items() if "uv build" in text] == ["build"]
    assert [name for name, text in commands.items() if "uv sync" in text] == ["test"]
    assert not re.search("uv (sync|run)|uvx|pytest", commands["build"])
    assert "uv run pytest" in commands["test"]
    assert set(jobs["publish"]["needs"]) == {"build", "test"}


def test_publish_downloads_the_exact_artifact_from_build():
    # Every job in a run shares artifact names, so `test` could replace `package` by name.
    jobs = WORKFLOWS["release.yml"]
    [upload] = [s for s in jobs["build"]["steps"] if "upload-artifact" in s.get("uses", "")]
    [download] = [s for s in jobs["publish"]["steps"] if "download-artifact" in s.get("uses", "")]
    assert upload.get("id")
    outputs = jobs["build"].get("outputs") or {}
    expected_output = f"${{{{ steps.{upload['id']}.outputs.artifact-id }}}}"
    names = [name for name, value in outputs.items() if value == expected_output]
    assert len(names) == 1
    options = download.get("with") or {}
    assert "name" not in options
    assert options.get("artifact-ids") == f"${{{{ needs.build.outputs.{names[0]} }}}}"
    assert options.get("digest-mismatch", "error") == "error"
    assert options.get("path") == "dist/"


def test_the_checks_that_github_waits_for_still_have_the_same_names():
    # With another name, nothing can be merged anymore.
    names = set()
    for file in ("test.yml", "site.yml"):
        for name, job in WORKFLOWS[file].items():
            matrix = list(job.get("strategy", {}).get("matrix", {}).values())
            names |= {f"{name} ({value})" for value in matrix[0]} if matrix else {name}
    assert names >= {"fast (3.12)", "fast (3.13)", "build"}
    assert len([name for name in names if name.startswith("docker (")]) == 3


@pytest.mark.skipif(os.name != "posix", reason="needs a normal shell")
def test_only_a_commit_on_main_is_released(tmp_path):
    steps = WORKFLOWS["release.yml"]["build"]["steps"]
    names = [step.get("name", "") for step in steps]
    check = steps[names.index("Check that this commit is on main")]
    assert names.index(check["name"]) < min(n for n, s in enumerate(steps) if "uv " in str(s))
    # The action gets only one commit without this, and then there is nothing to compare with.
    assert next(s for s in steps if "checkout" in s.get("uses", ""))["with"]["fetch-depth"] == 0

    def git(folder, *args):
        who = ("-c", "user.name=a", "-c", "user.email=a@example.com")
        subprocess.run(["git", *who, *args], cwd=folder, check=True, capture_output=True)

    server, copy = tmp_path / "server", tmp_path / "copy"
    server.mkdir()
    git(server, "init", "--initial-branch", "main")
    for text in ("first", "second"):
        git(server, "commit", "--allow-empty", "-m", text)
    git(server, "tag", "v1", "HEAD~1")
    git(server, "checkout", "-b", "other")
    git(server, "commit", "--allow-empty", "-m", "not on main")
    git(server, "tag", "v2")
    git(tmp_path, "clone", str(server), str(copy))
    for tag, fine in (("v1", True), ("v2", False)):
        git(copy, "checkout", tag)
        result = subprocess.run(["bash", "-e", "-c", check["run"]], cwd=copy, capture_output=True)
        assert (result.returncode == 0) == fine
