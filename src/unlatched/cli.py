"""Commands and prompts."""

import contextlib
import getpass
import os
import signal
import time
import traceback
from pathlib import Path
from typing import Annotated

import typer
from typer.core import TyperGroup

from unlatched import sandbox
from unlatched.compose import (
    ComposeError,
    Sandbox,
    add_proxy,
    build_sandbox,
    entry_candidates,
    find_real_addresses,
)
from unlatched.record import (
    AFTER_LOGOUT,
    BEFORE_LOGIN,
    LOGGED_IN,
    Exchange,
    Phase,
    load_recording,
    split_by_phase,
    summarize,
    what_is_missing,
)
from unlatched.sandbox import Parsed, SandboxError

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Prompts:
    """Everything that needs a person. Tests pass their own version."""

    def show(self, text: str = "") -> None:
        typer.echo(text)

    def confirm(self, question: str) -> bool:
        return typer.confirm(question)

    def ask(self, question: str, default: str | None = None) -> str:
        return typer.prompt(question, default=default)

    def wait(self, text: str) -> None:
        typer.prompt(text, default="", show_default=False, prompt_suffix="")


def run_app(
    compose_file: Path,
    person: Prompts,
    *,
    service: str | None = None,
    port: int | None = None,
    env_file: Path | None = None,
    keep: bool = False,
) -> None:
    """Do one run. Nothing starts before the user has seen what will change."""
    parsed = sandbox.parse_compose(compose_file, env_file)
    run_id = sandbox.new_run_id()
    canary = sandbox.new_canary()
    options = {
        "compose_dir": compose_file.absolute().parent,
        "run_id": run_id,
        "run_dir": sandbox.run_dir(run_id),
        "test_env": parsed.test_env,
    }
    preview = build_sandbox(parsed.project, **options)
    _show_changes(person, preview, parsed, env_file)
    if not person.confirm("Start this app in the sandbox?"):
        raise KeyboardInterrupt

    entry = _choose_entry(person, parsed.project, service, port)
    public = f"127.0.0.1:{sandbox.free_port()}"
    replacements = _ask_replacements(person, parsed.project, public)
    built = build_sandbox(parsed.project, **options, replacements=replacements)
    compose = add_proxy(
        built.compose,
        run_id=run_id,
        addon=sandbox.ADDON,
        recordings=sandbox.recording_file(run_id).parent,
        user=f"{os.getuid()}:{os.getgid()}",
        canary=canary,
        entry=entry,
        port=int(public.rpartition(":")[2]),
    )

    finished = False
    try:
        sandbox.create_run_dir(run_id)
        sandbox.pull_images([s["image"] for s in compose["services"].values()])
        person.show("\nChecking that Docker can isolate the app...")
        sandbox.check_isolation(run_id)
        person.show("Starting the app. This can take a few minutes the first time...")
        try:
            sandbox.start(run_id, compose, built.copies)
            sandbox.wait_until_ready(run_id, f"http://{public}", entry[0])
        except SandboxError:
            _explain_failure(person, run_id, built)
            raise
        _show_address(person, public)
        recorded = _record_steps(person, run_id, public, canary)
        _show_summary(person, recorded)
        finished = True
    finally:
        if keep and finished:
            person.show(f"The app keeps running. Remove it with: unlatched clean {run_id}")
        else:
            person.show("\nRemoving the sandbox...")
            _clean_up(run_id)


def _show_changes(person: Prompts, preview: Sandbox, parsed: Parsed, env_file: Path | None) -> None:
    person.show("unlatched starts a copy of this app with empty data. Your own files, volumes and")
    person.show("settings are not used. This is different from your compose file:")
    groups = (
        ("Removed, because it gives the app power over this machine:", lambda c: c.host_power),
        ("Can change how the app behaves:", lambda c: c.warning and not c.host_power),
        ("Also different:", lambda c: not c.warning and not c.host_power),
    )
    for title, belongs in groups:
        changes = [c for c in preview.changes if belongs(c)]
        if changes:
            person.show(f"\n{title}")
            for change in changes:
                person.show(f"  {change.service}  {change.key}: {change.what}")
    if parsed.blank_variables:
        person.show(f"\nVariables without a value: {', '.join(parsed.blank_variables)}")
    if not env_file and any(c.key == "env_file" for c in preview.changes):
        person.show("\nIf the app needs the settings from its env_file, stop here and pass test")
        person.show("values with --env-file.")
    person.show()


def _choose_entry(
    person: Prompts, project: dict, service: str | None, port: int | None
) -> tuple[str, int]:
    candidates = entry_candidates(project, service, port)
    if len(candidates) == 1:
        return candidates[0]
    unclear = ComposeError("Can't tell what to open. Choose it with --service and --port.")
    if not candidates:
        raise unclear
    person.show("\nWhich one do you open in the browser?")
    for number, (name, target) in enumerate(candidates, 1):
        person.show(f"  {number}. {name}, port {target}")
    answer = person.ask("Number", "1").strip()
    if answer not in map(str, range(1, len(candidates) + 1)):
        raise unclear
    return candidates[int(answer) - 1]


def _ask_replacements(person: Prompts, project: dict, public: str) -> dict:
    found = find_real_addresses(project, public)
    if found:
        person.show("\nThese settings look like addresses of your real app or other servers. With")
        person.show("these values, the app could send your browser there. Press Enter to accept")
        person.show("the suggestion. The new address does not work yet: the app starts after this.")
    replacements = {}
    for address in found:
        person.show(f"\n  {address.service}  {address.key} = {address.value}")
        replacements[address.service, address.key] = person.ask("  Use", address.suggestion)
    return replacements


def _show_address(person: Prompts, public: str) -> None:
    person.show(f"\nThe app is ready. Open http://{public}")
    port = int(public.rpartition(":")[2])
    command = tunnel_command(os.environ.get("SSH_CONNECTION", ""), getpass.getuser(), port)
    if command:
        person.show(
            "\nYou are connected over SSH, so this address only works on the server. To open"
        )
        person.show(
            "it on your own computer, run this there in a second terminal and leave it open:"
        )
        person.show(f"\n  {command}\n")


def _record_steps(
    person: Prompts, run_id: str, public: str, canary: str
) -> dict[Phase, list[Exchange]]:
    """Guide the user through the three steps. Each one ends when they press Enter."""
    files = f"http://{public}/__unlatched__/canary"
    steps = (
        (
            BEFORE_LOGIN,
            None,
            "Open the login page in a private window. Don't log in yet.\n"
            "The private window keeps cookies from your other apps out of the sandbox.",
            "Press Enter when the login page is open. ",
        ),
        (
            LOGGED_IN,
            "account 1",
            "Sign up or log in, with a password you don't use anywhere else. Then:\n"
            f"  - Create something and name it {canary}\n"
            f"  - Upload one of these files, if the app has uploads:\n"
            f"      {files}.txt\n"
            f"      {files}.png\n"
            "  - Click around: open what you made, your profile, settings and downloads.\n"
            "Stay logged in.",
            "Press Enter when you have seen everything you want to test. ",
        ),
        (
            AFTER_LOGOUT,
            None,
            "Log out in the browser.",
            "Press Enter when you are logged out. ",
        ),
    )
    recording = sandbox.recording_file(run_id)
    phases: list[Phase] = []
    for number, (name, account, text, prompt) in enumerate(steps, 1):
        phase = Phase(name, account, time.time())
        phases.append(phase)
        person.show(f"\nStep {number} of {len(steps)}: {name}\n{text}\n")
        while True:
            person.wait(prompt)
            exchanges = split_by_phase(load_recording(recording), phases)[phase]
            missing = what_is_missing(name, exchanges, canary)
            if not missing or person.confirm(f"{missing} Go on anyway?"):
                break
        if number == 1 and exchanges and exchanges[0].sent_cookies:
            person.show(
                "\nYour browser already sent cookies, probably from another app or an earlier"
            )
            person.show("run. Press Ctrl+C and start again in a private window for a clean result.")
    return split_by_phase(load_recording(recording), phases)


def _show_summary(person: Prompts, recorded: dict[Phase, list[Exchange]]) -> None:
    person.show("\nRecorded:")
    for phase, exchanges in recorded.items():
        summary = summarize(exchanges)
        requests = "request" if summary.total == 1 else "requests"
        pages = "different page" if summary.replayable == 1 else "different pages"
        person.show(
            f"  {phase.name}: {summary.total} {requests}, {summary.replayable} {pages} to test"
        )
        for why, count in summary.skipped.items():
            person.show(f"    {count} skipped: {why}")
    person.show("\nThe checks are not built yet, so this run did not look for leaks.")


def tunnel_command(ssh_connection: str, user: str, port: int) -> str | None:
    """Build the command that makes the address work on the computer the user sits at.

    We keep listening on 127.0.0.1, so the test app is never open to the whole network.
    """
    parts = ssh_connection.split()
    if len(parts) != 4:
        return None
    _, _, server, ssh_port = parts
    option = "" if ssh_port == "22" else f"-p {ssh_port} "
    return f"ssh -N -L {port}:127.0.0.1:{port} {option}{user}@{server}"


def _explain_failure(person: Prompts, run_id: str, built: Sandbox) -> None:
    logs = sandbox.app_logs(run_id)
    person.show(f"\nThe last messages from the app:\n{logs}")
    if cause := sandbox.likely_cause(logs, built.changes):
        person.show(f"\nLikely cause: {cause.service}  {cause.key}: {cause.what}")


# --- Being stopped ----------------------------------------------------------


@contextlib.contextmanager
def _stoppable():
    """Treat Ctrl+C, a closed terminal and `kill` the same: stop once, then clean up in peace."""

    def stop(*_):
        _ignore_signals()
        raise KeyboardInterrupt

    previous = {number: signal.signal(number, stop) for number in STOP_SIGNALS}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _ignore_signals() -> None:
    for number in STOP_SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def _clean_up(run_id: str) -> None:
    _ignore_signals()
    sandbox.cleanup(run_id)


@contextlib.contextmanager
def _exit_codes():
    """Exit with 2 for every failure, because 1 means that something was found."""
    try:
        with _stoppable():
            yield
    except (ComposeError, SandboxError) as error:
        typer.echo(f"\n{error}", err=True)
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
        if args and args[0] not in self.commands and args[0] != "--help":
            args = ["run", *args]
        return super().parse_args(ctx, args)


app = typer.Typer(cls=_RunByDefault, add_completion=False, no_args_is_help=True)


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
    keep: Annotated[bool, typer.Option("--keep", help="Leave the app running.")] = False,
) -> None:
    """Start an app in a sandbox. `run` can be left out."""
    with _exit_codes():
        run_app(compose_file, Prompts(), service=service, port=port, env_file=env_file, keep=keep)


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
                _clean_up(found)
                typer.echo(f"Removed {found}.")


if __name__ == "__main__":
    app()
