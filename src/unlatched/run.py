"""One complete run: start the app, use it, test it, report and clean up."""

import contextlib
import getpass
import os
import signal
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from unlatched import automatic, sandbox
from unlatched.automatic import AutomaticBrowser, StrangerCheck
from unlatched.compare import OldReport, compare
from unlatched.compose import (
    ComposeError,
    RealAddress,
    Sandbox,
    add_dns,
    add_proxy,
    all_settings,
    build_sandbox,
    entry_candidates,
    find_real_addresses,
    own_names,
    own_ports,
    untested_ports,
)
from unlatched.record import (
    AFTER_LOGOUT,
    BEFORE_LOGIN,
    LOGGED_IN,
    SIGNING_IN,
    Contacted,
    Exchange,
    Phase,
    load_lookups,
    load_recording,
    server_names,
    split_by_phase,
    what_is_missing,
)
from unlatched.replay import (
    LogoutCheck,
    OtherAccountCheck,
    Replayer,
    check_after_logout,
    check_listings,
    check_logged_out,
    check_other_account,
    check_well_known,
    find_own_address,
    look_again,
)
from unlatched.report import Report, build_report, to_text
from unlatched.sandbox import Parsed, SandboxError

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Person(Protocol):
    """Whoever runs unlatched. Tests pass a fake one."""

    interactive: bool  # False: there is nobody to answer questions

    def show(self, text: str = "") -> None: ...
    def confirm(self, question: str) -> bool: ...
    def ask(self, question: str, default: str) -> str: ...
    def wait(self, text: str) -> None: ...


@dataclass(frozen=True)
class Options:
    service: str | None = None
    port: int | None = None
    env_file: Path | None = None
    keep: bool = False
    manual: bool = False
    login: tuple[str, str] | None = None
    compare: OldReport | None = None


def run_app(compose_file: Path, person: Person, options: Options = Options()) -> Report:  # noqa: B008
    """Do one run. Nothing starts before the user has seen what will change."""
    parsed = sandbox.parse_compose(compose_file, options.env_file)
    run_id, canary = sandbox.new_run_id(), sandbox.new_canary()
    port = sandbox.free_port()
    public = f"127.0.0.1:{port}"
    settings = {
        "compose_dir": compose_file.absolute().parent,
        "run_id": run_id,
        "run_dir": sandbox.run_dir(run_id),
        "test_env": parsed.test_env,
    }
    preview = build_sandbox(parsed.project, **settings)
    addresses = find_real_addresses(parsed.project, public)
    _show_changes(person, preview, parsed, options)
    if not options.manual:
        _show_replacements(person, addresses)
    if not person.confirm("Start this app in the sandbox?"):
        raise KeyboardInterrupt

    entry = _choose_entry(person, parsed.project, options)
    ports = own_ports(parsed.project, entry)
    replacements = {(a.service, a.key): a.suggestion for a in addresses}
    if options.manual:
        addresses = find_real_addresses(parsed.project, public, ports)
        replacements = _ask_replacements(person, addresses)
    built = build_sandbox(parsed.project, **settings, replacements=replacements)
    user = f"{os.getuid()}:{os.getgid()}"
    compose = add_proxy(
        built.compose,
        run_id=run_id,
        addon=sandbox.ADDON,
        recordings=sandbox.recording_file(run_id).parent,
        user=user,
        canary=canary,
        entry=entry,
        port=port,
    )
    notes = sandbox.lookups_file(run_id).parent
    compose = add_dns(compose, run_id=run_id, script=sandbox.LOOKUPS, notes=notes, user=user)

    finished = False
    try:
        sandbox.create_run_dir(run_id)
        _get_ready(person, compose, options)
        started = time.time()
        person.show("Checking that Docker can isolate the app...")
        sandbox.check_isolation(run_id)
        person.show("Starting the app. This can take a few minutes the first time...")
        try:
            sandbox.start(run_id, compose, built.copies)
            sandbox.wait_until_ready(run_id, f"http://{public}", entry[0])
        except SandboxError:
            _explain_failure(person, run_id, built)
            raise
        logins = [
            # The sandbox version also has the test values from --env-file.
            *automatic.logins_from_compose(built.compose),
            *automatic.logins_from_logs(sandbox.app_logs(run_id, lines=300)),
        ]
        images = {name: s["image"] for name, s in built.compose["services"].items()}
        own = find_own_address(Replayer(f"http://{public}"), all_settings(built.compose), ports)
        test = _Test(person, run_id, port, canary, options, logins, own_names(compose), images, own)
        skipped_ports = untested_ports(parsed.project, entry)
        report = test.run(compose_file, preview, started, skipped_ports)
        finished = True
    finally:
        if options.keep and finished:
            person.show(f"\nThe app keeps running on http://{public}")
            if own:
                person.show("Only use the commands from the report there.")
                _show_other_place(person, own)
            else:
                _show_tunnel(person, port)
            person.show(f"Remove it with: unlatched clean {run_id}")
        else:
            person.show("\nRemoving the sandbox...")
            clean_up(run_id)
    return report


# --- Using and testing the app ----------------------------------------------


class CannotEnter(Exception):
    """The automatic browser found no way in."""


class Recording:
    """What the proxy recorded, split into the phases of this run."""

    def __init__(self, run_id: str):
        self.file = sandbox.recording_file(run_id)
        self.phases: list[Phase] = []

    def start(self, name: str, account: str | None = None) -> None:
        self.phases.append(Phase(name, account, time.time()))

    def split(self) -> dict[Phase, list[Exchange]]:
        # Leave out what came before the first phase: a failed automatic try, for example.
        start = self.phases[0].started
        exchanges = [e for e in load_recording(self.file) if e.started >= start]
        return split_by_phase(exchanges, self.phases)

    def current(self) -> list[Exchange]:
        return self.split()[self.phases[-1]]


class _Test:
    def __init__(self, person, run_id, port, canary, options, compose_logins, names, images, own):
        self.person = person
        self.run_id = run_id
        self.port = port
        self.canary = canary
        self.options = options
        self.compose_logins = compose_logins
        self.names = names  # of the containers in the sandbox
        self.images = images  # by service
        self.own = own  # the address that the app needs, if it doesn't work on every address
        self.recording = Recording(run_id)

    def run(
        self, compose_file: Path, preview: Sandbox, started: float, skipped_ports: list[str]
    ) -> Report:
        with contextlib.ExitStack() as stack:
            visitor = self.get_in(stack)
            replayer = Replayer(f"http://127.0.0.1:{self.port}")
            recorded = self.recording.split()
            self.person.show("\nAsking for the same pages without a login...")
            logged_out = check_logged_out(replayer, recorded, canary=self.canary, started=started)
            listings = check_listings(replayer, recorded, canary=self.canary)
            well_known = check_well_known(replayer, recorded)

            # Before the logout, because this check needs both sessions.
            stranger = visitor.second_account()
            if stranger.sign_up:
                second = self.recording.current()
                others = check_other_account(replayer, logged_out, second, canary=self.canary)
                look_again(replayer, logged_out)
            else:
                why = stranger.no_sign_up.removeprefix(NOT_TESTED)
                others = OtherAccountCheck(not_tested=why)

            self.recording.start(AFTER_LOGOUT)
            problem = visitor.log_out()
            if problem:
                logout = LogoutCheck(not_tested=problem)
            else:
                logout = check_after_logout(replayer, logged_out, self.recording.current())
            # At the end, because this fails to log in on purpose.
            stranger = visitor.come_back_as_a_stranger(stranger)
            looked_up = load_lookups(sandbox.lookups_file(self.run_id), self.run_id, self.names)
            contacted = Contacted(looked_up, visitor.contacted)

        used = [e for phase, group in recorded.items() if phase.account for e in group]
        report = build_report(
            app=compose_file.name,
            url=f"http://127.0.0.1:{self.port}",
            logged_out=logged_out,
            listings=listings,
            logout=logout,
            changes=preview.changes,
            opened_by=visitor.name,
            canary_seen=any(e.canary_sent or e.canary_received for e in used),
            stranger=stranger,
            others=others,
            well_known=well_known,
            contacted=contacted,
            images=[
                {"service": name, "image": image, "digest": sandbox.image_digest(image)}
                for name, image in self.images.items()
            ],
            untested_ports=skipped_ports,
            own=visitor.own or "",
        )
        if old := self.options.compare:
            report.comparison = compare(
                old, report.findings, report.pages, report.closed, report.images
            )
        self.person.show("\n" + to_text(report))
        return report

    def get_in(self, stack: contextlib.ExitStack):
        """Get to the point where someone is logged in and has used the app."""
        if not self.options.manual:
            browser = AutomaticBrowser(
                self.run_id,
                self.port,
                self.canary,
                own=self.own,
                login=self.options.login,
                compose_logins=self.compose_logins,
            )
            stack.enter_context(browser)
            visitor = ByBrowser(self.person, self.recording, browser, self.own)
            try:
                visitor.use_the_app()
                return visitor
            except CannotEnter as problem:
                if not self.person.interactive:
                    raise SandboxError(
                        f"The automatic browser could not get in: {problem}. Nothing was tested. "
                        "Pass a login with --user and --password, or use --manual."
                    ) from None
                # An open page can keep sending requests, and those are not the user's.
                browser.close()
                self.person.show(f"\nThe automatic browser could not get in: {problem}.")
                self.person.show("Please do it yourself, in your own browser. If your account")
                self.person.show(f"already exists, try {browser.user} with {browser.password}")
                self.recording.phases.clear()
        visitor = ByHand(self.person, self.recording, self.port, self.canary, self.own)
        visitor.use_the_app()
        return visitor


NOT_TESTED = "not tested: "


def not_tested(why: str) -> StrangerCheck:
    return StrangerCheck(no_login=NOT_TESTED + why, no_sign_up=NOT_TESTED + why)


class ByBrowser:
    """The automatic browser does everything."""

    name = "the automatic browser"

    def __init__(
        self,
        person: Person,
        recording: Recording,
        browser: AutomaticBrowser,
        own: str | None = None,
    ):
        self.person = person
        self.recording = recording
        self.browser = browser
        self.own = own

    @property
    def contacted(self) -> list[str]:
        return server_names(self.browser.contacted)

    def do(self, command: str) -> dict:
        answer = self.browser.do(command)
        if not answer["ok"]:
            raise CannotEnter(answer["why"])
        return answer

    def use_the_app(self) -> None:
        if self.own:
            self.person.show(f"\nThis app uses http://{self.own} as its own address. The automatic")
            self.person.show("browser opens that one inside the sandbox, not on this machine.")
        self.person.show("\nOpening the app as a new visitor...")
        self.recording.start(BEFORE_LOGIN)
        setup = self.do("before")["setup"]
        self.person.show("Trying to get in...")
        # Apart, because these pages are neither public by design nor private.
        self.recording.start(SIGNING_IN)
        self.person.show(f"  {self.do('enter')['how']}")
        if setup:
            # Only now the app has a start page and a login page for visitors.
            self.do("pause")
            self.recording.start(BEFORE_LOGIN)
            self.do("before again")
        self.person.show("Saving test data and clicking around. This can take a few minutes...")
        self.recording.start(LOGGED_IN, "account 1")
        done = self.do("use")
        self.person.show(
            f"  opened {done['pages']} pages, sent {done['made']} forms, "
            f"uploaded {done['uploads']} files"
        )

    def log_out(self) -> str | None:
        """Log out. Return why that did not work, if it didn't."""
        self.person.show("Logging out, to test if the session really ends...")
        answer = self.browser.do("leave")
        return None if answer["ok"] else answer["why"]

    def second_account(self) -> StrangerCheck:
        self.person.show("Trying to make a second account, to test what that one can see...")
        answer = self.browser.do("pause")
        # Only now, so nothing from the first account ends up in this part of the recording.
        self.recording.start(LOGGED_IN, "account 2")
        if answer["ok"]:
            answer = self.browser.do("second")
        if not answer.pop("ok"):
            return not_tested(answer["why"])
        return StrangerCheck(**answer)

    def come_back_as_a_stranger(self, so_far: StrangerCheck) -> StrangerCheck:
        self.person.show("Trying to get in as a stranger...")
        answer = self.browser.do("stranger")
        if not answer.pop("ok"):
            return replace(so_far, no_login=NOT_TESTED + answer["why"])
        return replace(so_far, **answer)


class ByHand:
    """The user does it in their own browser, and presses Enter after each step."""

    name = "you, in your own browser"
    contacted = None  # we can't see what someone's own browser loads from other servers
    own = None  # someone's own browser always uses the address of the sandbox

    def __init__(
        self,
        person: Person,
        recording: Recording,
        port: int,
        canary: str,
        own: str | None = None,
    ):
        self.leads_to = own
        self.person = person
        self.recording = recording
        self.port = port
        self.canary = canary

    def use_the_app(self) -> None:
        if self.leads_to:
            self.person.show()
            _show_other_place(self.person, self.leads_to)
            self.person.show("So this test may not work well in your own browser.")
            if not self.person.confirm("Go on anyway?"):
                raise KeyboardInterrupt
        url = f"http://127.0.0.1:{self.port}"
        self.person.show(f"\nThe app is ready. Open {url}")
        _show_tunnel(self.person, self.port)
        self.recording.start(BEFORE_LOGIN)
        self.step(
            1,
            "Open the login page in a private window. Don't log in yet.\n"
            "The private window keeps cookies from your other apps out of the sandbox.",
            "Press Enter when the login page is open. ",
        )
        first = self.recording.current()
        if first and first[0].sent_cookies:
            self.person.show("\nYour browser already sent cookies, probably from another app or an")
            self.person.show("earlier run. Press Ctrl+C and start again in a private window for a")
            self.person.show("clean result.")

        self.recording.start(LOGGED_IN, "account 1")
        self.step(
            2,
            "Sign up or log in, with a password you don't use anywhere else. Then:\n"
            f"  - Create something and name it {self.canary}\n"
            "  - Upload one of these files, if the app has uploads, and open it there:\n"
            f"      {url}/__unlatched__/canary.txt\n"
            f"      {url}/__unlatched__/canary.png\n"
            "  - Click around: open what you made, your profile, settings and downloads.\n"
            "Stay logged in.",
            "Press Enter when you have seen everything you want to test. ",
        )

    def log_out(self) -> str | None:
        self.step(3, "Log out in the browser.", "Press Enter when you are logged out. ")
        return None

    def second_account(self) -> StrangerCheck:
        return not_tested("only the automatic browser does this")

    def come_back_as_a_stranger(self, so_far: StrangerCheck) -> StrangerCheck:
        return so_far

    def step(self, number: int, text: str, prompt: str) -> None:
        name = self.recording.phases[-1].name
        self.person.show(f"\nStep {number} of 3: {name}\n{text}\n")
        while True:
            self.person.wait(prompt)
            missing = what_is_missing(name, self.recording.current(), self.canary)
            if not missing or self.person.confirm(f"{missing} Go on anyway?"):
                return


# --- Before the start -------------------------------------------------------


def _show_changes(person: Person, preview: Sandbox, parsed: Parsed, options: Options) -> None:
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
    if not options.env_file and any(c.key == "env_file" for c in preview.changes):
        person.show("\nIf the app needs the settings from its env_file, stop here and pass test")
        person.show("values with --env-file.")
    person.show()


def _show_replacements(person: Person, addresses: list[RealAddress]) -> None:
    if addresses:
        person.show("These look like addresses of your real app or other servers, so the sandbox")
        person.show("uses its own address instead:")
        for address in addresses:
            person.show(f"  {address.service}  {address.key}: {address.value}")
        person.show()


def _ask_replacements(person: Person, addresses: list[RealAddress]) -> dict:
    if addresses:
        person.show("\nThese settings look like addresses of your real app or other servers. With")
        person.show("these values, the app could send your browser there. Press Enter to accept")
        person.show("the suggestion. The new address does not work yet: the app starts after this.")
    replacements = {}
    for address in addresses:
        person.show(f"\n  {address.service}  {address.key} = {address.value}")
        replacements[address.service, address.key] = person.ask("  Use", address.suggestion)
    return replacements


def _choose_entry(person: Person, project: dict, options: Options) -> tuple[str, int]:
    candidates = entry_candidates(project, options.service, options.port)
    if len(candidates) == 1:
        return candidates[0]
    names = ", ".join(f"{name} on port {port}" for name, port in candidates)
    unclear = ComposeError(
        "Can't tell which part of the app to open. Choose it with --service and --port."
        + (f" Found: {names}." if names else "")
    )
    if not candidates or not person.interactive:
        raise unclear
    person.show("\nWhich one do you open in the browser?")
    for number, (name, target) in enumerate(candidates, 1):
        person.show(f"  {number}. {name}, port {target}")
    answer = person.ask("Number", "1").strip()
    if answer not in map(str, range(1, len(candidates) + 1)):
        raise unclear
    return candidates[int(answer) - 1]


def _get_ready(person: Person, compose: dict, options: Options) -> None:
    images = [service["image"] for service in compose["services"].values()]
    if not options.manual:
        if not sandbox.has_image(automatic.IMAGE):
            person.show(
                "Downloading the automatic browser. It needs about 2.5 GB on disk, and this"
            )
            person.show("only happens once. With --manual you use your own browser instead.")
        images.append(automatic.IMAGE)
    sandbox.pull_images(images)
    if not options.manual:
        automatic.download_packages()


# --- Messages ---------------------------------------------------------------


def _show_other_place(person: Person, own: str) -> None:
    person.show(f"Careful: this app can send your browser to http://{own}. That is not")
    person.show("the sandbox, and it can be your real app.")


def _explain_failure(person: Person, run_id: str, built: Sandbox) -> None:
    logs = sandbox.app_logs(run_id)
    person.show(f"\nThe last messages from the app:\n{logs}")
    if cause := sandbox.likely_cause(logs, built.changes):
        person.show(f"\nLikely cause: {cause.service}  {cause.key}: {cause.what}")


def _show_tunnel(person: Person, port: int) -> None:
    command = tunnel_command(os.environ.get("SSH_CONNECTION", ""), getpass.getuser(), port)
    if command:
        person.show(
            "\nYou are connected over SSH, so this address only works on the server. To open"
        )
        person.show(
            "it on your own computer, run this there in a second terminal and leave it open:"
        )
        person.show(f"\n  {command}\n")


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


# --- Cleanup ----------------------------------------------------------------


def ignore_signals() -> None:
    for number in STOP_SIGNALS:
        signal.signal(number, signal.SIG_IGN)


def clean_up(run_id: str) -> None:
    ignore_signals()
    sandbox.cleanup(run_id)
