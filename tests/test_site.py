"""The website must not say anything different from the program."""

import re
from pathlib import Path

from typer.main import get_command

from unlatched.cli import app

ROOT = Path(__file__).parents[1]
PAGE = ROOT / "site/src/content/docs/docs/options.md"


def options_in(command) -> set[str]:
    options = command.get_params(command.make_context("", ["--"], resilient_parsing=True))
    return {name for option in options for name in option.opts if name.startswith("-")}


def test_the_docs_have_every_option_and_no_others():
    # Every option has its own heading, such as "### `--yes`, `-y`".
    headings = re.findall(r"^### (.*`-.*)$", PAGE.read_text(), re.M)
    documented = set(re.findall(r"`(-[\w-]+)", " ".join(headings)))
    unlatched = get_command(app)
    assert documented == options_in(unlatched) | options_in(unlatched.commands["run"])


def test_the_example_on_the_site_has_no_folders_of_a_real_computer():
    for file in (ROOT / "site/src/data").iterdir():
        assert "/home/" not in file.read_text()


def test_issue_forms_block_blank_issues_and_warn_about_real_app_findings():
    import yaml

    templates = ROOT / ".github/ISSUE_TEMPLATE"
    config = yaml.safe_load((templates / "config.yml").read_text())
    assert config["blank_issues_enabled"] is False
    forms = sorted(p for p in templates.glob("*.yml") if p.name != "config.yml")
    assert len(forms) >= 2  # bug form plus idea/question form so nothing is lost
    for path in forms:
        form = yaml.safe_load(path.read_text())
        text = path.read_text().lower()
        assert "never both" in text, path.name
        checks = [
            opt
            for item in form["body"]
            if item["type"] == "checkboxes"
            for opt in item["attributes"]["options"]
        ]
        assert any(
            opt.get("required")
            and "finding" in opt["label"].lower()
            and "image" in opt["label"].lower()
            for opt in checks
        ), path.name
    bug_text = (templates / "bug.yml").read_text()
    assert "--keep" in bug_text
    assert "docker compose version" in bug_text
    assert "never both" in (ROOT / "CONTRIBUTING.md").read_text().lower()


def test_docs_say_4_gb_and_name_docker_images_for_uninstall():
    for rel in (
        "README.md",
        "docs/pypi.md",
        "site/src/pages/index.astro",
        "site/src/content/docs/docs/index.md",
    ):
        text = (ROOT / rel).read_text()
        assert "4 GB" in text, rel
        assert "3 GB" not in text and "2.5 GB" not in text, rel
    for rel in ("README.md", "site/src/content/docs/docs/questions.md"):
        text = (ROOT / rel).read_text()
        assert "mcr.microsoft.com/playwright/python" in text, rel
        assert "mitmproxy/mitmproxy" in text, rel
