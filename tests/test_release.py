"""What people see on PyPI and GitHub must fit this version."""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]


def test_the_changelog_starts_with_this_version():
    versions = re.findall(r"^## (\S+)", (ROOT / "CHANGELOG.md").read_text(), re.M)
    assert versions[0] == PROJECT["version"]


def test_the_page_on_pypi_only_has_full_links():
    # PyPI doesn't know our files, so a link such as `docs/images/logo.svg` leads nowhere.
    page = (ROOT / PROJECT["readme"]).read_text()
    links = re.findall(r"\]\(([^)]+)\)|(?:src|href)=\"([^\"]+)\"", page)
    assert links
    assert [a or b for a, b in links if not (a or b).startswith("https://")] == []
