"""The script that runs tests in parts: it may never hide a test that failed or didn't run."""

import in_parts
import pytest


@pytest.fixture
def run(tmp_path, monkeypatch, capfd):
    """Run a made-up test file in parts. Gives the exit code and what was on the screen."""
    monkeypatch.chdir(tmp_path)

    def run(code, parts=2, *options):
        (tmp_path / "test_example.py").write_text(code)
        return in_parts.main(
            [str(parts), "-q", *options, "test_example.py"]
        ), capfd.readouterr().out

    return run


FIVE = """
import pytest
from pathlib import Path

@pytest.mark.parametrize("name", ["a", "b c", "d::e", "[f]", "é"])
def test_it(name):
    with Path("ran.txt").open("a") as file:
        file.write(ascii(name) + chr(10))

def test_left_out():
    raise AssertionError
"""


@pytest.mark.parametrize("parts", [1, 2, 3])
def test_every_test_runs_once_and_the_options_go_to_pytest(run, tmp_path, parts):
    code, screen = run(FIVE, parts, "-k", "not left_out")
    assert code == 0, screen
    ran = (tmp_path / "ran.txt").read_text().splitlines()
    assert sorted(ran) == sorted(map(ascii, ["a", "b c", "d::e", "[f]", "é"]))
    # One part after the other.
    places = [screen.index(f"=== Part {n} of {parts} ===") for n in range(1, parts + 1)]
    assert places == sorted(places)
    assert screen.count(" passed, ") == parts
    assert screen.endswith("All 5 tests ran, and every part passed.\n")


@pytest.mark.parametrize("broken", [1, 2])
def test_a_failure_in_any_part_is_a_failure(run, broken):
    code, screen = run(f"def test_1(): assert {broken} != 1\ndef test_2(): assert {broken} != 2")
    assert code == 1
    assert f"FAILED test_example.py::test_{broken}" in screen
    assert screen.endswith(f"\nPart {broken} failed, with exit code 1.\n")


def test_a_part_without_tests_is_a_failure(run):
    code, screen = run("def test_1(): pass")
    assert code == 1
    assert screen.endswith("\nPart 2 failed, with exit code 5.\n")


def test_no_parts_at_all_is_a_failure(run):
    code, screen = run("def test_1(): pass", 0)
    assert code == 1
    assert screen.endswith("\nFound no tests.\n")


def test_a_test_that_ran_in_no_part_is_a_failure(run):
    # This part stops halfway and still says that everything is fine.
    stops = "import os\ndef test_1(): os._exit(0)\ndef test_2(): pass\ndef test_3(): pass"
    code, screen = run(stops)
    assert code == 1
    assert screen.endswith(
        "\nDid not run to the end: test_example.py::test_1"
        "\nDid not run to the end: test_example.py::test_3\n"
    )


def test_a_part_that_hangs_is_stopped_and_named(run, monkeypatch):
    # Otherwise GitHub stops the whole job, and then nobody sees any output.
    monkeypatch.setattr(in_parts, "TIME_LIMIT", 5)
    code, screen = run("import time\ndef test_1(): time.sleep(60)\ndef test_2(): pass")
    assert code == 1
    assert "1 passed" in screen
    assert "\nPart 1 was stopped, because it took too long.\n" in screen
    assert screen.endswith("\nDid not run to the end: test_example.py::test_1\n")
