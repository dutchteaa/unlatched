"""Commands and prompts."""

import contextlib
import os
import signal
import sys
import traceback
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, NoReturn

import typer
from typer.core import TyperGroup

if sys.platform == "win32":
    # Here, because loading the rest already fails on Windows, with an error that says nothing.
    typer.echo(
        "unlatched only works on Linux, with the normal Docker Engine. "
        "A virtual machine with Linux works too.",
        err=True,
    )
    raise SystemExit(2)

from unlatched import sandbox
from unlatched.compare import ReportError, load_report
from unlatched.compose import ComposeError
from unlatched.record import RecordingError
from unlatched.report import save_report
from unlatched.run import STOP_SIGNALS, Options, clean_up, ignore_signals, run_app
from unlatched.sandbox import SandboxError, printable


class Prompts:
    """The person at the terminal. With `yes`, there is nobody to ask."""

    def __init__(self, yes: bool = False):
        self.yes = yes
        self.interactive = not yes and sys.stdin.isatty()

    def show(self, text: str = "") -> None:
        typer.echo(printable(text))

    def confirm(self, question: str) -> bool:
        return self.yes or typer.confirm(printable(question))

    def ask(self, question: str, default: str) -> str:
        shown = printable(default)
        answer = typer.prompt(printable(question), default=shown)
        return default if answer == shown else answer

    def wait(self, text: str) -> None:
        typer.prompt(printable(text), default="", show_default=False, prompt_suffix="")


# --- Being stopped ----------------------------------------------------------


@contextlib.contextmanager
def _stoppable():
    """Treat Ctrl+C, a closed terminal and `kill` the same: stop once, then clean up in peace."""

    def stop(*_):
        ignore_signals()
        raise KeyboardInterrupt

    previous = {number: signal.signal(number, stop) for number in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


@contextlib.contextmanager
def _exit_codes():
    """Exit with 2 for every failure, because 1 means that something was found."""
    try:
        with _stoppable():
            yield
    except (ComposeError, SandboxError, ReportError, RecordingError) as error:
        _fail(str(error))
    except (KeyboardInterrupt, typer.Abort):
        _fail("Stopped.")
    except typer.Exit:
        raise
    except BrokenPipeError:
        _fail("Stopped, because nobody reads the output anymore.")
    except Exception:
        _fail(traceback.format_exc())


def _fail(why: str) -> NoReturn:
    try:
        typer.echo(f"\n{printable(why)}", err=True)
        sys.stdout.flush()
    except OSError:
        # The terminal is closed, or the other side of a `|` is gone. Python would try once more at
        # the end, and then stop with another code.
        nowhere = os.open(os.devnull, os.O_WRONLY)
        for output in (1, 2):
            os.dup2(nowhere, output)
    raise typer.Exit(2) from None


# --- Commands ---------------------------------------------------------------


class _RunByDefault(TyperGroup):
    """Make `unlatched docker-compose.yml` mean `unlatched run docker-compose.yml`."""

    def parse_args(self, ctx, args):
        if args and args[0] not in [*self.commands, "--help", "--version"]:
            args = ["run", *args]
        return super().parse_args(ctx, args)


app = typer.Typer(cls=_RunByDefault, add_completion=False, no_args_is_help=True)


def _show_version(wanted: bool) -> None:
    if wanted:
        typer.echo(f"unlatched {version('unlatched')}")
        raise typer.Exit


@app.callback()
def main(
    _: Annotated[
        bool,
        typer.Option("--version", callback=_show_version, is_eager=True, help="Show the version."),
    ] = False,
) -> None:
    """Find out what your self-hosted apps leave open, before someone else does.

    Example: unlatched docker-compose.yml

    Run `unlatched run --help` to see all options.
    """


@app.command()
def run(
    compose_file: Annotated[Path, typer.Argument(help="The docker-compose.yml of the app.")],
    service: Annotated[str | None, typer.Option(help="The service to open.")] = None,
    port: Annotated[
        int | None, typer.Option(min=1, max=65535, help="The port inside that service.")
    ] = None,
    env_file: Annotated[
        Path | None, typer.Option(help="File with test values. Never use your real one.")
    ] = None,
    user: Annotated[
        str | None, typer.Option(help="Log in with this name instead of signing up.")
    ] = None,
    password: Annotated[
        str | None,
        typer.Option(envvar="UNLATCHED_PASSWORD", help="Password for --user."),
    ] = None,
    manual: Annotated[
        bool, typer.Option("--manual", help="Use the app yourself, in your own browser.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Don't ask any questions.")] = False,
    output: Annotated[Path, typer.Option(help="Folder to save the report in.")] = Path("."),
    compare: Annotated[
        Path | None, typer.Option(help="An earlier unlatched-report.json, to see what is new.")
    ] = None,
    keep: Annotated[
        bool, typer.Option("--keep", help="Leave the app running after the report.")
    ] = False,
) -> None:
    """Test an app. `run` can be left out."""
    if (user is None) != (password is None):
        raise typer.BadParameter("--user and --password belong together")
    if manual and yes:
        raise typer.BadParameter("--manual needs you, so it can't be used with --yes")
    with _exit_codes():
        options = Options(
            service=service,
            port=port,
            env_file=env_file,
            keep=keep,
            manual=manual,
            login=(user, password) if user else None,
            output=output,
            # Now, because the new report can have the same name and replace it.
            compare=load_report(compare) if compare else None,
        )
        report = run_app(compose_file, Prompts(yes), options)
        existed = any(
            (output / name).exists() for name in ("unlatched-report.md", "unlatched-report.json")
        )
        try:
            saved = " and ".join(map(str, save_report(report, output)))
        except OSError as error:
            why = str(error) if error.strerror else "the folder changed at the same moment"
            typer.echo(f"\nCould not save the report: {printable(why)}", err=True)
        else:
            note = (
                " (replaced the earlier report; use --output to keep separate runs)"
                if existed
                else ""
            )
            typer.echo(f"\nSaved as {printable(saved)}{note}")
        if report.found:
            raise typer.Exit(1)
        if report.incomplete:
            raise typer.Exit(2)  # or a script would take it for a clean result


@app.command()
def clean(
    run_id: Annotated[str | None, typer.Argument(help="Only this run.")] = None,
) -> None:
    """Remove what earlier runs left behind."""
    with _exit_codes():
        runs = sandbox.leftover_runs()
        if run_id is not None:
            if run_id not in runs:
                raise SandboxError(f"There is nothing left from a run called {run_id}.")
            runs = [run_id]
        others = sandbox.not_ours() if run_id is None else []
        if not runs:
            typer.echo("Nothing to remove.")
        failed = False
        for found in runs:
            if typer.confirm(f"Remove run {found}? It may still be in use in another terminal"):
                try:
                    clean_up(found)
                except SandboxError as error:  # the others can still go
                    typer.echo(f"\n{printable(str(error))}\n", err=True)
                    failed = True
                else:
                    typer.echo(f"Removed {found}.")
        if others:
            typer.echo(
                "These were not removed. They have a label of unlatched, but they may be a real "
                f"app of yours, or a run by another user: {printable(', '.join(others))}"
            )
        if failed:
            raise typer.Exit(2)


if __name__ == "__main__":
    app()
