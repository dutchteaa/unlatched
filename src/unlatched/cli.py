"""Commands and prompts."""

import contextlib
import signal
import sys
import traceback
from importlib.metadata import version
from pathlib import Path
from typing import Annotated

import typer
from typer.core import TyperGroup

from unlatched import sandbox
from unlatched.compare import ReportError, load_report
from unlatched.compose import ComposeError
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
        return self.yes or typer.confirm(question)

    def ask(self, question: str, default: str) -> str:
        return typer.prompt(question, default=default)

    def wait(self, text: str) -> None:
        typer.prompt(text, default="", show_default=False, prompt_suffix="")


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
    except (ComposeError, SandboxError, ReportError) as error:
        typer.echo(f"\n{printable(str(error))}", err=True)
        raise typer.Exit(2) from None
    except (KeyboardInterrupt, typer.Abort):
        typer.echo("\nStopped.", err=True)
        raise typer.Exit(2) from None
    except typer.Exit:
        raise
    except Exception:
        traceback.print_exc()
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
    """Find out what your self-hosted apps leave open, before someone else does."""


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
        try:
            saved = " and ".join(map(str, save_report(report, output)))
            typer.echo(f"\nSaved as {saved}")
        except OSError as error:
            typer.echo(f"\nCould not save the report: {error}", err=True)
        if report.found:
            raise typer.Exit(1)
        if report.too_little or report.crashed or report.not_loaded:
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
        if not runs:
            typer.echo("Nothing to remove.")
        for found in runs:
            if typer.confirm(f"Remove run {found}? It may still be in use in another terminal"):
                clean_up(found)
                typer.echo(f"Removed {found}.")
        if run_id is None and (others := sandbox.not_ours()):
            typer.echo(
                "These were not removed, because they have a label of unlatched but may be a real "
                f"app of yours: {printable(', '.join(others))}"
            )


if __name__ == "__main__":
    app()
