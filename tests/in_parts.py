"""Run tests in a few parts at the same time, because tests with a browser spend most time waiting.

    uv run python tests/in_parts.py 3 -m docker tests/test_automatic.py

Everything after the number goes to pytest. The output comes at the end, one part after the other.
It fails if a part fails, if a part has no tests, and if a test didn't run in any part.
"""

import subprocess
import sys
import tempfile
import time
from pathlib import Path

import pytest

# Less than the `timeout-minutes` in test.yml, or GitHub stops us before we can show any output.
TIME_LIMIT = 25 * 60


class Part:
    """Runs inside pytest. Keeps the tests of one part, and writes down which ones ran."""

    def __init__(self, number, parts, folder):
        self.number, self.parts = number, parts
        self.all, self.ran = folder / f"all-{number}", folder / f"ran-{number}"

    @pytest.hookimpl(trylast=True)  # after pytest itself took out what `-m` doesn't want
    def pytest_collection_modifyitems(self, config, items):
        self.all.write_text("".join(f"{item.nodeid}\n" for item in items))
        mine = items[self.number - 1 :: self.parts]
        config.hook.pytest_deselected(items=[item for item in items if item not in mine])
        items[:] = mine

    def pytest_runtest_logfinish(self, nodeid):
        with self.ran.open("a") as file:
            file.write(f"{nodeid}\n")


def names(folder, kind):
    """The tests that the parts wrote down, each one once and in the same order."""
    lines = [line for file in sorted(folder.glob(kind)) for line in file.read_text().splitlines()]
    return list(dict.fromkeys(lines))


def run_parts(parts, options, folder):
    print(f"Running in {parts} parts. The output comes when all of them are done.", flush=True)
    deadline = time.monotonic() + TIME_LIMIT
    running, problems = [], []
    for number in range(1, parts + 1):
        command = [sys.executable, __file__, f"{number}/{parts}", str(folder), *options]
        with (folder / f"output-{number}").open("w") as output:
            running.append(subprocess.Popen(command, stdout=output, stderr=subprocess.STDOUT))
    for number, part in enumerate(running, 1):
        try:
            code = part.wait(max(0, deadline - time.monotonic()))
            if code != 0:
                problems.append(f"Part {number} failed, with exit code {code}.")
        except subprocess.TimeoutExpired:
            # shortcut: its containers stay, which is fine on GitHub, where the machine goes away.
            part.kill()
            part.wait()
            problems.append(f"Part {number} was stopped, because it took too long.")
        print(f"\n=== Part {number} of {parts} ===")
        print((folder / f"output-{number}").read_text(errors="replace"))

    # A part can also stop halfway without an error, so don't only believe the exit codes.
    every, ran = names(folder, "all-*"), names(folder, "ran-*")
    problems += [f"Did not run to the end: {name}" for name in every if name not in ran]
    if not every:
        problems.append("Found no tests.")
    print("\n".join(problems) or f"All {len(every)} tests ran, and every part passed.")
    return 1 if problems else 0


def main(arguments):
    which, *options = arguments
    if "/" in which:  # we started this one ourselves, see `run_parts`
        number, parts = map(int, which.split("/"))
        return pytest.main(options[1:], plugins=[Part(number, parts, Path(options[0]))])
    with tempfile.TemporaryDirectory() as folder:
        return run_parts(int(which), options, Path(folder))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
