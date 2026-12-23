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
