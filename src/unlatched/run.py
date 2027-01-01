"""One complete run: start the app, use it, test it, report and clean up."""

import contextlib
import getpass
import os
import re
import shlex
import signal
import time
from collections.abc import Callable, Container, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

from unlatched import automatic, sandbox
from unlatched.addon import HTTPS_HEADER
from unlatched.automatic import AutomaticBrowser, SetupCode, StrangerCheck, find_setup_code
from unlatched.browser import (
    CAPTCHA,
    EVERY_PAGE_FAILED,
    MAX_PLACES,
    NOTHING_SENT,
    ONLY_ERRORS,
    TOO_MANY_REQUESTS,
    VERIFY_EMAIL,
)
from unlatched.classify import Result, Verdict
from unlatched.compare import OldReport, compare
from unlatched.compose import (
    HTTPS_PORTS,
    Change,
    ComposeError,
    RealAddress,
    Sandbox,
    add_dns,
    add_proxy,
    all_settings,
    build_sandbox,
    container_ports,
    entry_candidates,
    find_real_addresses,
    local_places,
    one_line,
    only_docker_knows,
    other_ports,
    own_names,
    own_ports,
    private_values,
    published_ports,
    untested_ports,
)
from unlatched.help import (
    NAME,
    OWN_IMAGE,
    REPORT_HERE,
    Facts,
    Private,
    help_text,
    image_name,
    without_details,
)
from unlatched.record import (
    AFTER_LOGOUT,
    BEFORE_LOGIN,
    LOGGED_IN,
    MORE_NAMES,
    SIGNING_IN,
    Contacted,
    Exchange,
    Phase,
    load_lookups,
    load_recording,
    server_names,
    split_address,
    split_by_phase,
    what_is_missing,
)
from unlatched.replay import (
    APP_REFUSES,
    APP_SILENT,
    LoginHeaderCheck,
    LogoutCheck,
    OtherAccountCheck,
    Replayer,
    TimeLimit,
    WellKnownCheck,
    before_login,
    browser_of,
    by_a_visitor,
    check_after_logout,
    check_listings,
    check_logged_out,
    check_login_headers,
    check_not_banned,
    check_other_account,
    check_still_there,
    check_well_known,
    find_own_address,
    find_way_out,
    look_again,
    private_passwords,
)
from unlatched.report import (
    WITHOUT_LOGIN,
    OpenApp,
    Report,
    build_report,
    save_private,
    to_text,
)
from unlatched.sandbox import Parsed, SandboxError
from unlatched.well_known import KINDS

STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)


class Person(Protocol):
    """Whoever runs unlatched. Tests pass a fake one."""

    interactive: bool  # False: there is nobody to answer questions

    def show(self, text: str = "") -> None: ...
    def confirm(self, question: str) -> bool: ...
    def ask(self, question: str, default: str) -> str: ...
    def wait(self, text: str) -> None: ...


@dataclass(frozen=True)
class Step:
    """What a coding agent asks for. See docs/plans/agent-mode.md."""

    tool: str  # "browse", "phase" or "finish"
    values: dict


class Agent(Protocol):
    """A coding agent that uses the app. Tests pass a fake one."""

    def next(self, ours: str, theirs: str, seconds: float) -> Step | None:
        """Answer the last step, and wait for the next one. None: it took too long.

        `ours` is our own text. `theirs` can have text of the app in it.
        """


@dataclass(frozen=True)
class Options:
    service: str | None = None
    port: int | None = None
    env_file: Path | None = None
    keep: bool = False
    manual: bool = False
    login: tuple[str, str] | None = None
    compare: OldReport | None = None
    output: Path | None = None  # the folder for the help file
    agent: Agent | None = None  # who uses the app, in place of the automatic browser
    # Gets the run ID before anything exists, to clean up if this whole program is killed.
    started: Callable[[str], None] | None = None


def run_app(compose_file: Path, person: Person, options: Options = Options()) -> Report:  # noqa: B008
    """Do one run. Nothing starts before the user has seen what will change."""
    parsed = sandbox.parse_compose(compose_file, options.env_file)
    run_id, canary = sandbox.new_run_id(), sandbox.new_canary()
    # Not one from the compose file, because the proxy sees by the port which part you want.
    port = sandbox.free_port(avoid=published_ports(parsed.project))
    public = f"127.0.0.1:{port}"
    settings = {
        "compose_dir": compose_file.absolute().parent,
        "run_id": run_id,
        "run_dir": sandbox.run_dir(run_id),
        "test_env": parsed.test_env,
        "built": {**sandbox.own_images(parsed.project), **parsed.built},
        "home": parsed.home,
    }
    preview = build_sandbox(parsed.project, **settings)
    if compose_file.is_symlink() or compose_file.absolute().parent.is_symlink():
        real = one_line(f"this file is really {compose_file.resolve()}")
        preview.changes.insert(0, Change(one_line(compose_file.name), "link", real))
    addresses = find_real_addresses(parsed.project, public)
    _show_changes(person, preview, parsed, options)
    if not options.manual:
        _show_replacements(person, addresses)
    if not person.confirm("Start this app in the sandbox?"):
        raise KeyboardInterrupt

    entry = _choose_entry(person, parsed.project, options)
    places = local_places(parsed.project, entry)
    replacements = {(a.service, a.key): a.suggestion for a in addresses}
    if options.manual:
        addresses = find_real_addresses(parsed.project, public, own_ports(parsed.project, entry))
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
        places=places,
        only_browser=not options.manual,
    )
    notes = sandbox.lookups_file(run_id).parent
    compose = add_dns(compose, run_id=run_id, script=sandbox.LOOKUPS, notes=notes, user=user)

    finished = False
    if options.started:
        options.started(run_id)
    try:
        sandbox.create_run_dir(run_id)
        _get_ready(person, compose, options, parsed.empty_in_image)
        started = time.time()
        person.show("Checking that Docker can isolate the app...")
        sandbox.check_isolation(run_id)
        person.show("Starting the app. This can take a few minutes the first time...")
        try:
            sandbox.start(run_id, compose, built.copies)
            sandbox.wait_until_ready(run_id, f"http://{public}", entry[0], tell=person.show)
            # Before anyone looks at the app.
            restarts = any("restart" in s for s in compose["services"].values())
            if restarts and sandbox.stop_restarts(run_id):
                sandbox.wait_until_ready(run_id, f"http://{public}", entry[0], tell=person.show)
        except SandboxError as error:
            # First, because a part that starts again can look different in a moment.
            gave_up_on = sandbox.gave_up_on(run_id, built.compose["services"])
            _explain_failure(
                *(person, run_id, built.changes),
                blank_variables=parsed.blank_variables,
                has_values=bool(options.env_file),
                error=str(error),
                stopped=sandbox.crashed_services(run_id, entry[0], *gave_up_on),
                gave_up_on=gave_up_on,
                refused_by=sandbox.refused_services(run_id, str(error)),
                silent=entry[0] if isinstance(error, sandbox.NoAnswer) else "",
            )
            raise
        logins = [
            # The sandbox version also has the test values from --env-file.
            *automatic.logins_from_compose(built.compose),
            *automatic.find_logins(run_id, entry[0]),
        ]
        project_name = parsed.project.get("name") or ""
        images = {
            name: (parsed.built[name].name if name in parsed.built else s["image"], s["image"])
            for name, s in built.compose["services"].items()
        }
        parts = Parts(
            run_id, port, parsed.project, entry, all_settings(built.compose), tell=person.show
        )
        private = [
            *private_values(preview.compose),
            *private_values(built.compose),
            *parsed.test_env.items(),
            *(("folder", part) for part in (compose_file.absolute().parent.name, project_name)),
            *(("container", name) for name in own_names(built.compose)),
        ]
        test = _Test(
            *(person, run_id, port, canary, options, logins, own_names(compose), images, parts),
            private=private,
            copies=built.copies,
            self_built={n for n, s in parsed.project["services"].items() if s.get("build")},
            test_values=parsed.test_env.values(),
            blank_variables=parsed.blank_variables,
        )
        report = test.run(compose_file, preview, started)
        finished = True
    finally:
        kept = False
        try:
            keep = options.keep and finished
            if keep and not _can_be_opened(run_id, port):
                person.show("\nThe sandbox can't be opened anymore, because its proxy stopped.")
                keep = False
            if keep:
                person.show(f"\nThe app keeps running on http://{public}")
                if parts.own:
                    person.show("Only use the commands from the report there.")
                    _show_other_place(person, parts.link(parts.own))
                else:
                    _show_tunnel(person, port)
                person.show(f"Remove it with: unlatched clean {run_id}")
                kept = True
            else:
                person.show("\nRemoving the sandbox...")
        finally:
            # A message can fail, for example because the terminal is closed. That may not stop
            # this. The app only keeps running if the user could read how to remove it.
            if not kept:
                try:
                    try:
                        clean_up(run_id)
                    except KeyboardInterrupt:
                        clean_up(run_id)  # the first Ctrl+C came just now, and the next are ignored
                except SandboxError as error:
                    if not finished:
                        raise
                    # The report is worth more than this, and nothing else would show it.
                    person.show(f"\nCould not remove everything: {error}")
                    person.show(f"Try it again with: unlatched clean {run_id}")
    return report


def _is_saved(exchanges: list[Exchange]) -> bool:
    """Tell if our test text is in the app. Sending it is not enough: the app can refuse it."""
    return any(
        e.canary_received and e.method == "GET" and 200 <= (e.status or 0) < 300 for e in exchanges
    )


def _can_be_opened(run_id: str, port: int) -> bool:
    """Let the user in, and tell if they can still reach the app.

    An error here may not cost them the report.
    """
    with contextlib.suppress(SandboxError):
        return sandbox.proxy_runs(run_id) and sandbox.let_people_in(run_id, port)
    return False


# --- Using and testing the app ----------------------------------------------


class CannotEnter(Exception):
    """The automatic browser found no way in."""

    def __init__(self, why: str, other_port: bool = False, no_login: bool = False):
        super().__init__(why)
        self.other_port = other_port  # it can only work on another port
        self.no_login = no_login  # nothing in the app says that there is a login


class Parts:
    """The addresses on localhost that lead to the app. It can have more than one part.

    The automatic browser can use all of them, because its container has a localhost of its own.
    """

    on_https: list[str] | None = None  # the answer of `https`, once we asked
    tell = None  # where to show why we are waiting for a slow part

    def __init__(
        self,
        run_id: str,
        port: int,
        project: dict,
        entry: tuple[str, int],
        settings: str,
        tell=None,
    ):
        self.run_id = run_id
        self.replayer = Replayer(
            *(f"http://127.0.0.1:{port}", sandbox.secret(run_id)),
            proxy_runs=lambda: sandbox.proxy_runs(run_id),
        )
        self.url = f"http://127.0.0.1:{port}"
        self.project = project
        self.entry = entry
        self.settings = settings  # the values of all environment variables
        self.places = local_places(project, entry)
        self.container_ports = container_ports(project, entry)
        self.ready: set[str] = set()
        self.own: str | None = None  # what the browser has to open, if our address is not enough
        self.tell = tell
        self.find_own()

    def find_own(self, asked: Iterable[str] = ()) -> bool:
        """Look for the address that the app needs. Return True if there is a new one."""
        if self.own:
            return False
        ports, others = own_ports(self.project, self.entry), other_ports(self.project, self.entry)
        own = find_own_address(self.replayer, self.settings, ports, others, asked)
        # Without a port, an https address can look like the one of another part on port 80.
        self.own = own if self.places.get(own) == self.entry else None
        return bool(self.own)

    def way_out(self) -> str | None:
        """Return where the app can send someone's own browser, if that is not the sandbox."""
        ports = [*own_ports(self.project, self.entry), *other_ports(self.project, self.entry)]
        host = find_way_out(self.replayer, self.settings, ports)
        return self.link(host) if host else None

    def https(self) -> list[str]:
        """List the addresses of the parts that speak HTTPS themselves. The proxy tells us."""
        parts = {self.entry: "/", **{self.places[h]: f"http://{h}/" for h in self.ready}}
        answers = {part: self.replayer.get(address, []) for part, address in parts.items()}
        places = {self.url.removeprefix("http://"): self.entry, **self.places}
        self.on_https = [
            host
            for host, container in places.items()
            if (answer := answers.get(container)) and answer.header(HTTPS_HEADER)
        ]
        return self.on_https

    def link(self, host: str) -> str:
        """Write this address the way the app itself uses it."""
        # After the test we can't ask anymore: the proxy can be gone, and the report is worth more.
        on_https = self.https() if self.on_https is None else self.on_https
        return f"{'https' if host in on_https else 'http'}://{host}"

    @property
    def others(self) -> dict[str, tuple[str, int]]:
        """Return the addresses that lead to another part than the one we open."""
        return {host: place for host, place in self.places.items() if place != self.entry}

    def wait_for(self, asked: set[str]) -> list[str]:
        """Wait for the parts that the pages ask for. Return the new ones."""
        new = sorted((asked & self.others.keys()) - self.ready)
        for host in new:
            # Go on if it never answers. The pages may be able to do without it.
            with contextlib.suppress(SandboxError):
                service = self.places[host][0]
                sandbox.wait_until_ready(
                    self.run_id, self.url, service, timeout=60, host=host, tell=self.tell
                )
        self.ready.update(new)
        return new

    def not_used(
        self, results: list[Result], well_known: WellKnownCheck
    ) -> tuple[list[str], list[str]]:
        """List the ports in the compose file that none of these results are about.

        First the ones that answered when we asked for the well-known addresses, and then the ones
        that were not tested at all.
        """
        pages = [
            r.path
            for r in results
            # Check 1 calls a redirect to https protected, but then we never saw that page.
            if r.verdict != Verdict.SKIPPED and split_address(r.path)[0] in well_known.works
        ]
        looked = [*(r.path for r in well_known.results), *well_known.closed]
        not_used = self._untested(pages)
        untested = self._untested(pages + looked)
        return [port for port in not_used if port not in untested], untested

    def _untested(self, paths: list[str]) -> list[str]:
        hosts = {split_address(path)[0] for path in paths}
        tested = [self.places[host] for host in hosts if host in self.places]
        return untested_ports(self.project, self.entry, *tested)


class Recording:
    """What the proxy recorded, split into the phases of this run."""

    def __init__(self, run_id: str):
        self.file = sandbox.recording_file(run_id)
        self.phases: list[Phase] = []
        self.visit: tuple[float, float, set[str], list[Exchange]] | None = None

    def other_browser(
        self, since: float, until: float, first: set[str], visitor: list[Exchange]
    ) -> None:
        """Leave out everything between these moments, and all that is not from `first` after it.

        `first` are the names that the browser of the account sends. `visitor` has what another one
        opened without a login.
        """
        self.visit = since, until, first, visitor

    def start(self, name: str, account: str | None = None) -> None:
        self.phases.append(Phase(name, account, time.time()))

    def split(self) -> dict[Phase, list[Exchange]]:
        # Leave out what came before the first phase: a failed automatic try, for example.
        start = self.phases[0].started
        exchanges = [e for e in load_recording(self.file) if e.started >= start]
        if not self.visit:
            return split_by_phase(exchanges, self.phases)
        since, until, first, visitor = self.visit
        exchanges = [
            e
            for e in exchanges
            if e.started < since or (e.started >= until and browser_of(e) in first)
        ]
        visited = Phase(BEFORE_LOGIN, None, since)
        return {**split_by_phase(exchanges, self.phases), visited: visitor}

    def current(self) -> list[Exchange]:
        return self.split()[self.phases[-1]]


class _Test:
    def __init__(
        self,
        person,
        run_id,
        port,
        canary,
        options,
        compose_logins,
        names,
        images,
        parts,
        *,
        private=(),
        copies=(),
        self_built=(),
        test_values=(),
        blank_variables=(),
    ):
        self.person = person
        self.run_id = run_id
        self.port = port
        self.canary = canary
        self.options = options
        self.compose_logins = compose_logins
        self.names = names  # of the containers in the sandbox
        self.images = images  # by service
        self.parts = parts
        self.private = private  # what must not be in the help file, with a name for each value
        self.self_built = self_built  # services with `build:` in the compose file
        self.test_values = test_values  # from --env-file
        self.blank_variables = list(blank_variables)  # variables without a value in the file
        self.copies = copies  # the user's own files that the app can see
        self.changes: list[Change] = []  # what is different from the compose file
        self.explained: list[str] = []  # parts that stopped, and the user knows it
        self.recording = Recording(run_id)

    def run(self, compose_file: Path, preview: Sandbox, started: float) -> Report:
        self.changes = preview.changes
        # Now, because later an error would come after we already found something.
        images = [
            {"service": name, "image": shown, "digest": sandbox.image_digest(image)}
            for name, (shown, image) in self.images.items()
        ]
        opened = time.time()  # what is older than this, the app made itself
        with contextlib.ExitStack() as stack:
            visitor = self.get_in(stack)
            replayer = self.parts.replayer
            https = self.parts.https()
            recorded = self.recording.split()
            to_compare = recorded
            if visitor.open_app:
                # There is no login to compare with, so everything was opened by a visitor. Leave
                # out the well-known addresses, or the check of those thinks that we did them here.
                opened_by_all = [
                    e
                    for exchanges in recorded.values()
                    for e in exchanges
                    if split_address(e.path)[1].partition("?")[0] not in KINDS
                ]
                to_compare = {Phase(BEFORE_LOGIN, None, 0.0): opened_by_all}
            else:
                self.person.show("\nAsking for the same pages without a login...")
            code = visitor.setup_code.code
            # The addresses that can be in the report. A login can be a part of an address too.
            paths = [e.path for p, es in recorded.items() if p.name != SIGNING_IN for e in es]
            passwords = private_passwords(
                [*self.compose_logins, *filter(None, [self.options.login])],
                [*paths, *KINDS],
            )
            logged_out = check_logged_out(
                *(replayer, to_compare),
                canary=self.canary,
                started=started,
                opened=opened,
                setup_code=code,
                passwords=passwords,
                names=visitor.names,
            )
            limit = replayer.limit
            if limit.error and not logged_out.results and not visitor.open_app:
                raise limit.error
            listings = check_listings(replayer, recorded, canary=self.canary, names=visitor.names)
            if not visitor.open_app:  # that everyone can open our file is the finding there
                logged_out.results += listings.files
            well_known = check_well_known(replayer, to_compare, self.parts.others)
            # Now and at the end, because some apps forget it after a few minutes.
            check_not_banned(replayer, logged_out)

            # Before the logout, because this check needs both sessions.
            # After an error, nothing may be sent anymore, so then we leave the browser alone too.
            stranger = StrangerCheck() if limit.error else visitor.second_account()
            if not stranger.sign_up and self.has_stopped():
                stranger = not_tested(limit.stopped)
            if stranger.sign_up:
                second = self.recorded_now()
                others = check_other_account(replayer, logged_out, second, canary=self.canary)
            # Also if there is no second account: this is how we know that the app still works.
            look_again(replayer, logged_out)
            if not stranger.sign_up:
                for reason in sorted({APP_SILENT, APP_REFUSES}.intersection(limit.not_complete)):
                    stranger = not_tested(reason)
                why = stranger.no_sign_up.removeprefix(NOT_TESTED)
                others = OtherAccountCheck(not_tested=why)

            self.recording.start(AFTER_LOGOUT)
            problem = None
            if not limit.error:
                with limit.keep_results():
                    problem = visitor.log_out()
            if (problem or limit.error) and self.has_stopped():
                problem = limit.stopped
            if problem:
                logout = LogoutCheck(not_tested=problem)
            else:
                logout = check_after_logout(replayer, logged_out, self.recorded_now())
            # At the end, because this fails to log in on purpose.
            if not limit.error:
                stranger = visitor.come_back_as_a_stranger(stranger)
            if not stranger.login and self.has_stopped():
                stranger = replace(stranger, no_login=NOT_TESTED + limit.stopped)
            login_headers = LoginHeaderCheck(not_tested=WITHOUT_LOGIN)
            if not visitor.open_app:
                self.person.show("Trying to get in with a header that says who we are...")
                login_headers = check_login_headers(
                    replayer, logged_out, visitor.names, canary=self.canary
                )
            # If every page got an answer, the app was there until the end.
            if not login_headers.tried or login_headers.unanswered:
                check_still_there(replayer, logged_out)
            check_not_banned(replayer, logged_out)
            # Then a login or a header that did not work was not really refused.
            for reason in sorted({APP_SILENT, APP_REFUSES}.intersection(limit.not_complete)):
                if not (stranger.login or stranger.no_login):
                    stranger = replace(stranger, no_login=NOT_TESTED + reason)
                if not (login_headers.user or login_headers.place or login_headers.not_tested):
                    login_headers = LoginHeaderCheck(not_tested=reason)
            looked_up = {}
            with limit.keep_results():
                looked_up = load_lookups(sandbox.lookups_file(self.run_id), self.run_id, self.names)
            more = looked_up.pop(MORE_NAMES, None) is not None or visitor.more_contacted
            contacted = Contacted(looked_up, visitor.contacted, more)
            crashed = []
            with limit.keep_results():
                crashed = self.explain_crashes()
            if any(map(only_docker_knows, visitor.not_reached)):
                limit.missed(CONTAINER)
            if self.has_stopped():
                self.person.show(f"\nCareful: the test stopped early. {limit.error}")

        used = [e for phase, group in recorded.items() if phase.account for e in group]
        only_looked_at, untested = self.parts.not_used(logged_out.results, well_known)
        report = build_report(
            app=compose_file.name,
            url=f"http://127.0.0.1:{self.port}",
            logged_out=logged_out,
            listings=listings,
            logout=logout,
            changes=preview.changes,
            opened_by=visitor.name,
            canary_seen=_is_saved(used) or bool(visitor.open_app),
            stranger=stranger,
            others=others,
            well_known=well_known,
            login_headers=login_headers,
            contacted=contacted,
            images=images,
            untested_ports=untested,
            well_known_only_ports=only_looked_at,
            crashed=crashed,
            not_complete=limit.not_complete,
            pages_left=visitor.pages_left,
            uploads_failed=visitor.uploads_failed,
            used=visitor.used,
            open_app=visitor.open_app,
            https=https,
            not_loaded=sorted(visitor.not_loaded),
            not_reached=sorted(visitor.not_reached),
            own=visitor.own or "",
            setup_code=code,
            passwords=passwords,
            kept=self.options.keep,
        )
        if old := self.options.compare:
            report.comparison = compare(
                old, report.findings, report.pages, report.closed, report.images
            )
        self.person.show("\n" + to_text(report))
        return report

    def recorded_now(self) -> list[Exchange]:
        """Return the requests of this phase. If we can't read them, the test ends here."""
        with self.parts.replayer.limit.keep_results():
            return self.recording.current()
        return []

    def has_stopped(self) -> bool:
        """Tell if the test had to stop, also if only the browser could have noticed it.

        To the browser, an app without our proxy looks like one without a button to log out.
        """
        limit = self.parts.replayer.limit
        if not limit.error:
            with limit.keep_results():
                self.parts.replayer.check_proxy()
        return bool(limit.error)

    def explain_crashes(self) -> list[str]:
        """Show why a part of the app stopped with an error, if that happened. Return the parts.

        The app can go on without its database, and then a clean result means nothing.
        """
        crashed = sandbox.crashed_services(self.run_id)
        if new := [name for name in crashed if name not in self.explained]:
            self.person.show(f"\nCareful: {', '.join(new)} stopped with an error.")
            changes = [c for c in self.changes if c.service in new]
            has_values = bool(self.options.env_file)
            _explain_failure(
                *(self.person, self.run_id, changes, new, self.blank_variables, has_values)
            )
            self.explained += new
        return crashed

    def missing_values(self) -> str:
        """Say which settings the app did not get, and how to give them. Empty if it got all."""
        missing = []
        if not self.options.env_file and any(c.key == "env_file" for c in self.changes):
            missing.append("The app did not get the values of its env_file.")
        if self.blank_variables:
            missing.append(f"These variables have no value: {', '.join(self.blank_variables)}.")
        if not missing:
            return ""
        return " ".join([*missing, "That can be the cause.", sandbox.HOW_TO_GIVE_VALUES])

    def get_in(self, stack: contextlib.ExitStack):
        """Get to the point where someone is logged in and has used the app."""
        setup_code, agent = SetupCode(), self.options.agent
        if not self.options.manual:
            browser = AutomaticBrowser(
                self.run_id,
                self.port,
                self.canary,
                own=self.parts.own,
                places=self.parts.places,
                container_ports=self.parts.container_ports,
                login=self.options.login,
                compose_logins=self.compose_logins,
                limit=self.parts.replayer.limit,
                **({"driven": True} if agent else {}),
            )
            stack.enter_context(browser)
            visitor = ByBrowser(self.person, self.recording, browser, self.parts)
            if agent:
                visitor = ByAgent(
                    *(self.person, self.recording, browser, self.parts),
                    *(self.options, self.canary, self.compose_logins),
                )
            try:
                visitor.use_the_app()
                return visitor
            except CannotEnter as problem:
                self.explain_crashes()
                if self.has_stopped():  # then no login and no other browser can help
                    raise self.parts.replayer.limit.error from None
                only_errors = str(problem).startswith((ONLY_ERRORS, EVERY_PAGE_FAILED))
                if only_errors and (entry := self.parts.entry[0]) not in self.explained:
                    # Only on the screen, because a log can have anything in it.
                    log = sandbox.app_logs(self.run_id, only=[entry])
                    self.person.show(f"\nThe last messages from the app:\n{log}")
                self.save_help(str(problem), browser, visitor.setup_code.code)
                broken = only_errors or str(problem) == NO_START
                missing = self.missing_values() if broken else ""
                if agent or not self.person.interactive:
                    advice = _cannot_enter_advice(
                        str(problem),
                        other_port=problem.other_port,
                        has_login=bool(self.options.login),
                    )
                    if agent and "--manual" in advice:
                        advice = ""  # an agent has no browser of its own
                    raise SandboxError(
                        f"The automatic browser could not get in: {problem}. Nothing was tested."
                        + (f" {missing}" if missing else "")
                        + advice
                    ) from None
                # An open page can keep sending requests, and those are not the user's.
                browser.remove()
                new_text = []
                if problem.no_login:
                    # Our browser saved the old text as a visitor. If the app does have a login,
                    # that text on a page is no proof that something private is open.
                    self.canary = sandbox.new_canary()
                    new_text = [self.canary]
                if not sandbox.let_people_in(self.run_id, self.port, *new_text):
                    raise SandboxError("The proxy of the sandbox stopped.") from None
                _show_cannot_enter(
                    *(self.person, problem, browser, missing), has_login=bool(self.options.login)
                )
                self.recording.phases.clear()
                setup_code = visitor.setup_code
        way_out = self.parts.way_out()
        if not setup_code.code:
            setup_code = find_setup_code(self.run_id)
        visitor = ByHand(
            *(self.person, self.recording, self.port, self.canary, way_out, setup_code),
            self.parts.replayer.limit,
            self.parts.replayer,
        )
        visitor.use_the_app()
        return visitor

    def save_help(self, why: str, browser: AutomaticBrowser, setup_code: str) -> None:
        """Save where the browser stopped, in a file that the user can share."""
        if not self.options.output:
            return
        logins = [*self.compose_logins, *filter(None, [self.options.login])]
        try:
            private = Private(
                [
                    *self.private,
                    *(("login", text) for login in logins for text in login),
                    *(("our name", name) for name in (browser.user, *browser.names)),
                    ("our password", browser.password),
                    ("setup-code", setup_code),
                ],
                files=[copy.source.read_text(errors="replace") for copy in self.copies],
                ours=[browser.config["address"]],
            )
            images = []
            for service, (shown, image) in self.images.items():
                if service in self.self_built or shown != image:
                    name = "built with docker compose build"
                elif sandbox.was_downloaded(image):
                    name = image_name(image, self.test_values)
                else:
                    name = OWN_IMAGE
                images.append((name, sandbox.image_digest(image)))
            changed = sorted({change.key for change in self.changes})
            facts = Facts(sandbox.versions(), images, changed)
            text = help_text(facts, why, browser.steps, private)
            self.options.output.mkdir(parents=True, exist_ok=True)
            path = save_private(self.options.output / NAME, text)
        except Exception:  # whatever goes wrong here, the user has to see the real problem
            self.person.show(f"\nCould not save {NAME}.")
            return
        self.person.show(f"\nSaved as {path}, to ask for help. Read it before you share it.")
        self.person.show(
            "See https://unlatched.dev/docs/questions/#the-browser-cant-log-in-what-now"
        )


NOT_TESTED = "not tested: "
CONTAINER = (
    "the pages load something from the address of a container, and a browser normally can't "
    "reach that"
)


def not_tested(why: str) -> StrangerCheck:
    return StrangerCheck(no_login=NOT_TESTED + why, no_sign_up=NOT_TESTED + why)


class ByBrowser:
    """The automatic browser does everything."""

    name = "the automatic browser"
    who = "the browser"  # who gets in
    open_app: OpenApp | None = None  # if there is no login, and we saw that visitors share things

    def __init__(
        self,
        person: Person,
        recording: Recording,
        browser: AutomaticBrowser,
        parts: Parts,
    ):
        self.person = person
        self.recording = recording
        self.browser = browser
        self.parts = parts
        self.setup_code = SetupCode()
        self.uploads_failed = False  # True: the app has a field for files, but none got in
        self.pages_left = False  # True: there was no time to open every page
        self.used = ""  # what the browser did in the app

    @property
    def own(self) -> str | None:
        return self.parts.own

    @property
    def names(self) -> list[str]:
        return self.browser.names

    @property
    def contacted(self) -> list[str]:
        return server_names(self.browser.contacted)

    @property
    def more_contacted(self) -> bool:
        return len(self.browser.contacted) >= MAX_PLACES

    @property
    def not_loaded(self) -> set[str]:
        return self.browser.not_loaded

    @property
    def not_reached(self) -> set[str]:
        return self.browser.not_reached

    def do(self, command: str, **values) -> dict:
        answer = self.browser.do(command, **values)
        if not answer["ok"]:
            other_port, no_login = answer.get("other_port", False), answer.get("no_login", False)
            raise CannotEnter(answer["why"], other_port, no_login)
        return answer

    def use_the_app(self) -> None:
        if self.own:
            self.show_own()
        self.do("first look")
        self.follow_the_pages()
        try:
            try:
                self.get_in()
            except CannotEnter:
                # With some apps, only the login itself shows which address they need.
                if not self.follow_the_pages():
                    raise
                self.recording.phases.clear()
                self.get_in()
        except CannotEnter as problem:
            if problem.no_login and self.works_without_login():
                return
            raise
        self.person.show("Saving test data and clicking around. This can take a few minutes...")
        self.recording.start(LOGGED_IN, "account 1")
        self.remember(self.do("use"))

    def works_without_login(self) -> bool:
        """Tell if one visitor can see what another one saved. Only then we can say something.

        We never know that an app has no login: we can also have missed it.
        """
        self.person.show("Found no login. Looking if visitors can use the app without one. This")
        self.person.show("can take a few minutes...")
        # This visitor has no account, but the checks look at what it opened in the same way.
        self.recording.start(LOGGED_IN, "account 1")
        done = self.browser.do("use", seconds=90)
        if not done["ok"] or not self.browser.do("pause")["ok"]:
            return False
        self.recording.start(BEFORE_LOGIN)  # someone else, who is new here
        seen = self.browser.do("visit")
        if not (seen["ok"] and seen["open"]):
            return False
        self.open_app = OpenApp(seen["page"], seen["password_page"])
        self.remember(done)
        return True

    def remember(self, done: dict) -> None:
        """Show what the browser did in the app, and keep it for the report."""
        unknown = done["dropped_upload"]
        self.remember_uploads(done)
        self.pages_left = done["pages_left"]
        did = [
            f"opened {_count(done['pages'], 'page')}, sent {_count(done['made'], 'form')}, "
            f"uploaded {_count(done['uploads'], 'file')}"
        ]
        if unknown:
            did.append("also sent a file, but the app did not show if it took it")
        for line in did:
            self.person.show(f"  {line}")
        self.used = ", ".join(did)

    def remember_uploads(self, done: dict) -> None:
        none = not done["uploads"] and not done["dropped_upload"]
        self.uploads_failed = bool(done["failed_uploads"] and none)

    def follow_the_pages(self) -> bool:
        """Get ready what the pages ask for. Return True if that changed something."""
        new = self.parts.wait_for(self.browser.asked)
        if new:
            self.person.show(f"\nIts pages also use {', '.join(map(self.parts.link, new))}.")
        moved = self.browser.asked and self.parts.find_own(self.browser.asked)
        if moved:
            self.show_own()
        return bool(new or moved)

    def show_own(self) -> None:
        own = self.parts.link(self.own)
        self.person.show(f"\nThis app uses {own} as its own address. The automatic")
        self.person.show("browser opens that one inside the sandbox, not on this machine.")

    def get_in(self) -> None:
        self.look_for_setup_code()
        self.person.show("\nOpening the app as a new visitor...")
        code, https = self.setup_code.code, self.parts.https()
        self.do("start over", address=self.own, setup_code=code, https=https)
        self.recording.start(BEFORE_LOGIN)
        setup = self.do("before")["setup"]
        self.person.show("Trying to get in...")
        # Apart, because these pages are neither public by design nor private.
        self.recording.start(SIGNING_IN)
        self.person.show(f"  {self.do('enter').get('how', 'got in')}")
        if setup:
            # Only now the app has a start page and a login page for visitors.
            self.do("pause")
            self.recording.start(BEFORE_LOGIN)
            self.do("before again")

    def look_for_setup_code(self) -> None:
        # Not earlier, because some apps only make this code when the first visitor comes.
        found = find_setup_code(self.parts.run_id)
        if found.code:  # keep the old one if the app removed the file after its setup
            self.setup_code = found
            self.person.show(f"\nThe log of the app names a file with a code: {found.path}. If the")
            self.person.show(f"setup asks for one, {self.who} uses that code.")

    def log_out(self) -> str | None:
        """Log out. Return why that did not work, if it didn't."""
        if self.open_app:
            return WITHOUT_LOGIN
        self.person.show("Logging out, to test if the session really ends...")
        answer = self.browser.do("leave")
        return None if answer["ok"] else self.why(answer)

    def why(self, answer: dict) -> str:
        """Return what goes in the report. An error can have text of the app in it."""
        why = without_details(answer["why"])
        if why != answer["why"]:
            self.person.show(f"  {answer['why']}")
        if answer.get("broken"):
            self.parts.replayer.limit.missed(why)
        return why

    def second_account(self) -> StrangerCheck:
        if self.open_app:
            return not_tested(WITHOUT_LOGIN)
        self.person.show("Trying to make a second account, to test what that one can see...")
        answer = self.browser.do("pause")
        # Only now, so nothing from the first account ends up in this part of the recording.
        self.recording.start(LOGGED_IN, "account 2")
        if answer["ok"]:
            answer = self.browser.do("second")
        if not answer.pop("ok"):
            return not_tested(self.why(answer))
        return StrangerCheck(**answer)

    def come_back_as_a_stranger(self, so_far: StrangerCheck) -> StrangerCheck:
        if self.open_app:
            return so_far
        self.person.show("Trying to get in as a stranger...")
        answer = self.browser.do("stranger")
        if not answer.pop("ok"):
            return replace(so_far, no_login=NOT_TESTED + self.why(answer))
        return replace(so_far, **answer)


TIME_FOR_CHECKS = 10 * 60  # seconds that the agent doesn't get, because the checks still come
MAX_LOGINS = 5  # that we tell the agent about, because a log can have many
MAX_SNAPSHOT = 8000  # characters
MAX_OPENED = 100  # addresses. The browser opens less, but a page can break into it
FILE_CHOSEN = (
    "The page asked for a file, and unlatched chose its test file. Not every page shows that. If "
    "there is a button to send the file, click on it."
)
TOO_SLOW = "the agent took too long"
NOT_SEEN = "we could not see that the agent was logged in"
# Where the agent can go from each phase, and what we say if it wants to go somewhere else.
NEXT = {
    "signing_in": (
        ["logged_in"],
        "Nothing is tested yet. So get in first, and then go on with the phase logged_in. To stop "
        "without a report, use unlatched_abort.",
    ),
    "logged_in": (
        ["second_account", "after_logout", "finish"],
        "The phase is still logged_in. From here, you can go on with the phase second_account or "
        "after_logout, or use unlatched_finish.",
    ),
    "second_account": (
        ["after_logout", "finish"],
        "The phase is still second_account. From here, you can go on with the phase after_logout, "
        "or use unlatched_finish.",
    ),
    "after_logout": (
        ["finish"],
        "The phase is still after_logout. From here, you can only use unlatched_finish.",
    ),
}
NOT_IN = (
    "The phase is still signing_in, because unlatched looked and did not see that you are logged "
    "in. Log in first. If you are sure that you are in, use the phase logged_in again with "
    "sure=true. Then the report says that the test is not complete."
)


class ByAgent(ByBrowser):
    """A coding agent gets in and adds what we missed, and we look if that is true.

    It never decides alone what counts as public or private. See docs/plans/agent-mode.md.
    """

    name = "a coding agent, with the automatic browser"
    who = "the agent"

    def __init__(
        self,
        person: Person,
        recording: Recording,
        browser: AutomaticBrowser,
        parts: Parts,
        options: Options,
        canary: str,
        compose_logins: Iterable[tuple[str, str]] = (),
    ):
        super().__init__(person, recording, browser, parts)
        self.agent = options.agent
        self.canary = canary
        self.limit = parts.replayer.limit
        self.opened = False  # True: the agent already had a browser before this one
        self.wants = ""  # the next phase that the agent asked for, or "finish"
        self.left_out = "the agent left this out"  # why a phase did not happen
        self.actions = 0  # what the agent did, without only looking
        self.seen: list[str] = []  # the pages that the browser opened, in the words of the app
        # The model is at another company, so the agent gets only the names of these.
        logins = list(dict.fromkeys([*filter(None, [options.login]), *compose_logins]))
        self.logins = 1 if options.login else min(len(logins), MAX_LOGINS)
        self.secrets: dict[str, str] = {}  # by name
        self.hidden: dict[str, str] = {}  # the name of each one that no answer may have
        private = private_passwords(logins)
        for number, (user, password) in enumerate(logins, 1):
            self.secrets |= {f"login{number}_user": user, f"login{number}_password": password}
        for name, value in self.secrets.items():
            if value in private or (name.endswith("_user") and "@" in value):
                self.hidden.setdefault(value, name)

    @property
    def names(self) -> list[str]:
        # The agent can type the code in a field that looks like one for a name, and the report
        # shows names.
        codes = {value for value, name in self.hidden.items() if name == "setup_code"}
        return [name for name in super().names if name not in codes]

    def do(self, command: str, **values) -> dict:
        try:
            return super().do(command, **values)
        except CannotEnter as problem:  # the agent gets to see this one too
            why = self.hide(str(problem))
            raise CannotEnter(why, problem.other_port, problem.no_login) from None

    def why(self, answer: dict) -> str:
        return super().why({**answer, "why": self.hide(answer["why"])})

    def remember(self, done: dict) -> None:
        super().remember(done)
        self.seen = done.get("opened", [])[:MAX_OPENED]

    def works_without_login(self) -> bool:
        return False  # that is for a run without an agent

    def look_for_setup_code(self) -> None:
        super().look_for_setup_code()
        if code := self.setup_code.code:
            self.secrets["setup_code"] = code
            self.hidden[code] = "setup_code"  # next to the ones of earlier tries

    def get_in(self) -> None:
        ours = self.open_as_visitor()
        while not self.is_in(self.drive("signing_in", ours)):
            # With some apps, only the login itself shows which address they need.
            if self.follow_the_pages():
                self.recording.phases.clear()
                ours = self.open_as_visitor()
            else:
                ours = NOT_IN
        # Always, because our guess if this was a setup is wrong for the apps that need an agent.
        # After a setup, only now the app has a start page and a login page for visitors.
        self.do("pause")
        self.recording.start(BEFORE_LOGIN)
        self.do("before again")

    def open_as_visitor(self) -> str:
        """Do the part before the login ourselves. Return what the agent has to do then."""
        self.look_for_setup_code()
        self.person.show("\nOpening the app as a new visitor...")
        # The browser doesn't get the code, because the agent types its name.
        self.do("start over", address=self.own, setup_code="", https=self.parts.https())
        self.recording.start(BEFORE_LOGIN)
        self.do("before")
        self.person.show("Now the agent tries to get in...")
        # Apart, because these pages are neither public by design nor private.
        self.recording.start(SIGNING_IN)
        lines = []
        if self.opened:
            lines = [
                "The pages need another address of the app, so unlatched opened it again there, "
                "with a new browser. If you already made an account, log in with that one."
            ]
        self.opened = True
        lines += [
            "The phase is signing_in. You are a new visitor of the app. Get in: sign up or log in. "
            "If the app has a setup, or first steps that you can't skip, finish those too.",
            "For a new account, use the name unlatched, the email unlatched@example.com and the "
            f"password {self.browser.password}. Don't choose another password, because unlatched "
            "tries simple ones later.",
            f"If you have to name something else, such as a team, use {self.canary}.",
            "Stay logged in. As soon as you can use the app, go on with the phase logged_in, "
            "because unlatched doesn't test what you open before that. Do that too if the pages "
            "don't load: then unlatched looks if the app needs another address.",
        ]
        names = [
            f"{{login{number}_user}} and {{login{number}_password}}: a login from the settings or "
            "the log of the app"
            for number in range(1, self.logins + 1)
        ]
        if self.setup_code.code:
            names.insert(0, "{setup_code}: the code that the setup of the app can ask for")
        if names:
            lines += [
                "You can use these names in a field or an address. unlatched puts in the value, "
                "and doesn't show it to you:",
                *(f"- {name}" for name in names),
            ]
        return "\n".join(lines)

    def is_in(self, step: Step) -> bool:
        if self.do("inside")["inside"]:
            return True
        if step.values.get("sure"):
            self.limit.missed(NOT_SEEN)  # then the checks can have nothing to compare with
            return True
        return False

    def use_the_app(self) -> None:
        super().use_the_app()
        self.actions = 0
        opened = "".join(f"- {self.hide(one_line(page))[:200]}\n" for page in self.seen)
        step = self.drive(
            "logged_in",
            f"The phase is logged_in. unlatched already used the app itself: {self.used}. Every "
            "page that it opened is in a list below, also the ones that it only found when it "
            "looked around once more. You don't have to do those again. Now add what it missed:\n"
            "- Make something new of each kind that it did not make, such as a note or a project, "
            f"name it {self.canary}, and open it.\n"
            "- If the app takes files at a place where it sent none, click on the button or the "
            "field for one. The browser picks our test file by itself. Open that file in the app "
            "too.\n"
            "- Open the private pages that are not in the list, such as a profile, settings and "
            "downloads.\n"
            "Don't log out. Then go on with the phase second_account, if visitors can sign up. Or "
            "with after_logout, or use unlatched_finish.",
            more=f"Opened by unlatched:\n{opened}\n",
        )
        while step and not step.values.get("sure"):
            missing = what_is_missing(LOGGED_IN, self.recording.current(), self.canary)
            if not missing:
                break
            step = self.drive(
                "logged_in",
                f"The phase is still logged_in. {missing} Save something with that text and open "
                "it. Or ask the same again with sure=true.",
            )
        self.used += f", and then {_count(self.actions, 'action')} of the agent"
        done = self.browser.do("uploads")
        if done["ok"]:
            self.remember_uploads(done)
        else:
            self.why(done)

    def second_account(self) -> StrangerCheck:
        if self.wants != "second_account":
            return not_tested(self.left_out)
        self.person.show("Now the agent tries to make a second account...")
        answer = self.browser.do("pause")
        # Only now, so nothing from the first account ends up in this part of the recording.
        self.recording.start(LOGGED_IN, "account 2")
        if answer["ok"]:
            answer = self.browser.do("someone else")
        if answer["ok"]:
            # These come from the browser, and a page can break into that. This is no place for
            # its text.
            user, email, password = (
                re.sub(r"[^a-zA-Z0-9@.-]", "", answer[name])[:50]
                for name in ("user", "email", "password")
            )
            self.drive(
                "second_account",
                "The phase is second_account. You are someone else now, in a new browser. Only "
                f"sign up and get in, with the name {user}, the email {email} and the password "
                f"{password}. Don't use another one. If there is a setup that you can't skip, "
                f"finish it, and if you have to name something there, call it {user}. unlatched "
                "looks around itself after that.\n"
                "Then go on with the phase after_logout, or use unlatched_finish. Do that too if "
                "the app doesn't let you sign up.",
                answer,
            )
            answer = self.browser.do("someone else done")
        if not answer.pop("ok"):
            self.left_out = self.why(answer)
            return not_tested(self.left_out)
        return StrangerCheck(**answer)

    def log_out(self) -> str | None:
        if self.wants != "after_logout":
            return self.left_out
        self.person.show("Now the agent logs out, to test if the session really ends...")
        answer = self.browser.do("back")
        if answer["ok"]:
            self.drive(
                "after_logout",
                "The phase is after_logout. You are the first account again. Log out the way "
                "people do that in this app. Then use unlatched_finish.",
                answer,
            )
            answer = self.browser.do("left")
        return None if answer["ok"] else self.why(answer)

    def drive(self, phase: str, ours: str, page: dict | None = None, more: str = "") -> Step | None:
        """Let the agent use the app until it asks for a phase that can come after this one.

        `more` comes before the first page, and can have text of the app in it. None: it was too
        slow or the browser stopped, and `left_out` says which one.
        """
        self.wants, start = "", 0
        # Before the login there is no result to keep, so there an error can end the run.
        do = self.do if phase == "signing_in" else self.browser.do
        page = page or do("look")
        while page["ok"]:
            # The time that the agent thinks counts too, because maybe nobody comes back.
            seconds = max(self.limit.left - TIME_FOR_CHECKS, 0)
            step = self.agent.next(self.hide(ours), more + self.describe(page, start), seconds)
            more = ""
            if step is None:
                if phase == "signing_in":
                    raise SandboxError("The agent took too long to get in. Nothing was tested.")
                self.limit.missed(TOO_SLOW)
                self.left_out = TOO_SLOW
                return None
            values = step.values
            if step.tool != "browse":
                wanted = "finish" if step.tool == "finish" else values.get("phase")
                allowed, ours = NEXT[phase]
                if wanted in allowed:
                    self.wants = wanted
                    return step
            elif values["action"] == "look":
                ours, start = "", values.get("start") or 0
                page = do("look", start=start)
            else:
                ours, start, text = "", 0, values.get("text") or ""
                if values["action"] in ("fill", "select", "goto"):
                    text = self.fill_in(text, in_address=values["action"] == "goto")
                self.actions += 1
                page = do("act", action=values["action"], ref=values.get("ref") or "", text=text)
                if page.get("file"):
                    ours = FILE_CHOSEN
        self.left_out = self.why(page)
        return None

    def fill_in(self, text: str, in_address: bool) -> str:
        """Put in the value for each `{name}` that we know."""

        def value(name: re.Match) -> str:
            secret = self.secrets.get(name[1], name[0])
            return quote(secret, safe="") if in_address and name[1] in self.secrets else secret

        return re.sub(r"\{(\w+)\}", value, text)

    def hide(self, text: str) -> str:
        """Put `{name}` in the place of each secret, the longest one first.

        An address can have `%40` for a character, and a text between quotes `\\"`.
        """
        secrets = sorted(self.hidden, key=len, reverse=True)
        if not secrets:
            return text

        def any_form(character: str) -> str:
            in_address = "".join(f"%{byte:02x}" for byte in character.encode(errors="replace"))
            return rf"(?:\\?{re.escape(character)}|{in_address})"

        pattern = "|".join(f"({''.join(map(any_form, secret))})" for secret in secrets)
        names = [f"{{{self.hidden[secret]}}}" for secret in secrets]
        return re.sub(pattern, lambda found: names[found.lastindex - 1], text, flags=re.I)

    def describe(self, page: dict, start: int) -> str:
        """Write down a page for the agent, without our secrets.

        Cut it here too, because a page can break into the browser. And only after the secrets are
        gone, or the first half of one could stay.
        """
        snapshot = self.hide(page["snapshot"])
        left = page["left"] + snapshot.count("\n", MAX_SNAPSHOT)
        snapshot = snapshot[:MAX_SNAPSHOT]
        lines = [
            f"Address: {self.hide(one_line(page['page']))[:300]}",
            f"Title: {self.hide(one_line(page['title']))[:200]}",
        ]
        if problem := self.hide(one_line(page["problem"]))[:500]:
            lines.append(f"Problem: {problem}")
        if left > 0:
            after = start + snapshot.count("\n") + 1
            lines.append(f"{left} more lines. To see them, use the action look with start={after}.")
        return "\n".join([*lines, "", snapshot])


class ByHand:
    """The user does it in their own browser, and presses Enter after each step."""

    name = "you, in your own browser"
    contacted = None  # we can't see what someone's own browser loads from other servers
    more_contacted = False
    not_loaded = not_reached = ()  # the same, but then they see it themselves
    own = None  # someone's own browser always uses the address of the sandbox
    names = ()  # we don't know what the user called their account
    uploads_failed = pages_left = False  # the same as with `not_loaded`
    used = ""
    open_app = None  # we can't know if someone logged in

    def __init__(
        self,
        person: Person,
        recording: Recording,
        port: int,
        canary: str,
        way_out: str | None = None,
        setup_code: SetupCode = SetupCode(),  # noqa: B008
        limit: TimeLimit | None = None,
        replayer: Replayer | None = None,
    ):
        self.limit = limit or TimeLimit()
        self.replayer = replayer
        self.way_out = way_out
        self.setup_code = setup_code
        self.person = person
        self.recording = recording
        self.port = port
        self.canary = canary

    def use_the_app(self) -> None:
        if self.way_out:
            self.person.show()
            _show_other_place(self.person, self.way_out)
            self.person.show("So this test may not work well in your own browser.")
            with self.limit.paused():
                go_on = self.person.confirm("Go on anyway?")
            if not go_on:
                raise KeyboardInterrupt
        url = f"http://127.0.0.1:{self.port}"
        self.person.show(f"\nThe app is ready. Open {url}")
        _show_tunnel(self.person, self.port)
        if self.setup_code.code:
            command = ["docker", "exec", self.setup_code.container, "cat", self.setup_code.path]
            self.person.show(
                "\nDoes its setup ask for a code? The log of the app names a file for that."
            )
            self.person.show("To see what is in it, run this in a second terminal:")
            self.person.show(f"\n  {shlex.join(command)}")
        self.recording.start(BEFORE_LOGIN)
        self.step(
            1,
            "Open the login page in a private window. Don't log in yet.\n"
            "The private window keeps cookies from your other apps out of the sandbox.\n"
            "Or a new app can start with a setup. Open that, but don't fill it in yet.\n"
            "No login page? Then open the start page.",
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
            "Sign up or log in, with a password you don't use anywhere else. Skip that if the app\n"
            "has no login. Then:\n"
            f"  - Create something and name it {self.canary}\n"
            "  - Upload one of these files, if the app has uploads, and open it there:\n"
            f"      {url}/__unlatched__/canary.txt\n"
            f"      {url}/__unlatched__/canary.png\n"
            "  - Click around: open what you made, your profile, settings and downloads.\n"
            "Stay logged in.",
            "Press Enter when you have seen everything you want to test. ",
        )
        with self.limit.paused():
            setup = self.person.ask(
                "Did the app start with a setup, without a login page? (yes/no)", "no"
            )
        if setup.strip().lower().startswith("y"):
            self.visit_login_page(url)

    def visit_login_page(self, url: str) -> None:
        """Let a visitor open the login page, because it did not exist before the setup."""
        self.person.show(
            "\nOne more step: open the login page as a visitor\n"
            f"Open {url} in a private window of another browser,\n"
            "such as Firefox if you use Chrome now. A new window of the same browser is not\n"
            "enough, because it can share your login.\n"
            "Don't log in there, and stay logged in here.\n"
            "Without another browser, just press Enter. Then the report can ask you to look at\n"
            "some pages that are open on purpose.\n"
        )
        since = time.time()
        with self.limit.paused():
            self.person.wait("Press Enter when the login page is open there. ")
        recorded = self.recording.split()
        before = before_login(recorded)
        logged_in = self.recording.current()
        seen = [e for e in logged_in if e.started >= since]
        logged_in = [e for e in logged_in if e.started < since]
        visitor = by_a_visitor(self.replayer, seen, before, logged_in) if self.replayer else []
        first = {browser_of(e) for e in [*before, *logged_in]}
        # If we saw no other one, it can be a new window of the first browser, without the login.
        until = time.time() if visitor == [] else since
        self.recording.other_browser(since, until, first, visitor or [])
        if visitor is None:
            self.person.show("\nThat browser has something of a login, or it was used for this app")
            self.person.show("before. So we don't use this step.")
        elif not visitor:
            self.person.show("\nWe saw no other browser, so we don't use this step.")

    def log_out(self) -> str | None:
        self.step(
            3,
            "Log out in the browser. If the app has no login, just press Enter.",
            "Press Enter when you are logged out. ",
        )
        return None

    def second_account(self) -> StrangerCheck:
        return not_tested("only the automatic browser does this")

    def come_back_as_a_stranger(self, so_far: StrangerCheck) -> StrangerCheck:
        return so_far

    def step(self, number: int, text: str, prompt: str) -> None:
        name = self.recording.phases[-1].name
        self.person.show(f"\nStep {number} of 3: {name}\n{text}\n")
        with self.limit.paused():
            while True:
                self.person.wait(prompt)
                missing = what_is_missing(name, self.recording.current(), self.canary)
                if not missing or self.person.confirm(f"{missing} Go on anyway?"):
                    return


# --- Before the start -------------------------------------------------------


def _show_changes(person: Person, preview: Sandbox, parsed: Parsed, options: Options) -> None:
    if preview.copies:
        person.show(
            "unlatched starts a copy of this app with empty data. Your volumes and settings"
        )
        person.show("are not used. Small files listed below are copied — check that they hold no")
        person.show("passwords or keys. This is different from your compose file:")
    else:
        person.show(
            "unlatched starts a copy of this app with empty data. Your own files, volumes and"
        )
        person.show("settings are not used. This is different from your compose file:")
    groups = (
        ("Removed, because it gives the app power over this machine:", lambda c: c.host_power),
        ("Can change how the app behaves:", lambda c: c.warning and not c.host_power),
        ("Also different:", lambda c: not c.warning and not c.host_power),
    )
    shown_group = False
    for title, belongs in groups:
        changes = [c for c in preview.changes if belongs(c)]
        if changes:
            # Only say "Also different:" when an earlier group was shown above it.
            if title != "Also different:" or shown_group:
                person.show(f"\n{title}")
            else:
                person.show()
            shown_group = True
            for change in changes:
                person.show(f"  {change.service}  {change.key}: {change.what}")
    if options.env_file:
        person.show(f"\nUsing test values from: {one_line(str(options.env_file))}")
    if parsed.blank_variables:
        person.show(f"\nVariables without a value: {', '.join(parsed.blank_variables)}")
    missing = []
    if not options.env_file and any(c.key == "env_file" for c in preview.changes):
        missing.append("the values of its env_file")
    if parsed.blank_variables:
        missing.append("these variables")
    if missing:
        what = " or ".join(missing)
        person.show(f"\nIf the app needs {what}, stop here and pass test values with")
        person.show("--env-file (never your real .env).")
    person.show()


def _show_replacements(person: Person, addresses: list[RealAddress]) -> None:
    if addresses:
        person.show("These look like addresses of your real app or other servers, so the sandbox")
        person.show("uses its own address instead:")
        for address in addresses:
            person.show(f"  {address.service}  {one_line(address.key)}: {address.value}")
        person.show()


def _ask_replacements(person: Person, addresses: list[RealAddress]) -> dict:
    if addresses:
        person.show("\nThese settings look like addresses of your real app or other servers. With")
        person.show("these values, the app could send your browser there. Press Enter to accept")
        person.show("the suggestion. The new address does not work yet: the app starts after this.")
    replacements = {}
    for address in addresses:
        person.show(f"\n  {address.service}  {one_line(address.key)} = {address.value}")
        replacements[address.service, address.key] = person.ask("  Use", address.suggestion)
    return replacements


def _choose_entry(person: Person, project: dict, options: Options) -> tuple[str, int]:
    candidates = entry_candidates(project, options.service, options.port)
    if len(candidates) == 1:
        return candidates[0]
    if not candidates and len(project["services"]) == 1:
        raise ComposeError(
            f"Can't tell which port of `{next(iter(project['services']))}` to open. Choose it with "
            "--port. The guide of the app says which one its pages use. That is the port inside "
            "the container, and not the one that you type in your browser."
        )
    names = ", ".join(f"{name} on port {port}" for name, port in candidates)
    unclear = ComposeError(
        "Can't tell which part of the app to open. Choose it with --service and --port. That is "
        "the port inside the container, and not the one that you type in your browser."
        + (f" Found: {names}." if names else "")
    )
    if not person.interactive:
        # Port 443 is often a proxy in front of the app. It can also be the app itself, so a person
        # may choose, and a script can read here what we did.
        plain = [c for c in candidates if c[1] not in HTTPS_PORTS]
        if len(plain) == 1:
            name, port = plain[0]
            person.show(f"\nOpening {name} on port {port}. Found: {names}.")
            person.show("If that is not the app, choose with --service and --port.")
            return plain[0]
    if not candidates or not person.interactive:
        raise unclear
    person.show("\nWhich one do you open in the browser?")
    for number, (name, target) in enumerate(candidates, 1):
        person.show(f"  {number}. {name}, port {target}")
    answer = person.ask("Number", "1").strip()
    if answer not in map(str, range(1, len(candidates) + 1)):
        raise unclear
    return candidates[int(answer) - 1]


def _get_ready(
    person: Person,
    compose: dict,
    options: Options,
    empty_in_image: dict[str, list[str]] | None = None,  # see Parsed
) -> None:
    images = [service["image"] for service in compose["services"].values()]
    if not options.manual:
        images.append(automatic.IMAGE)

    def tell(message: str) -> None:
        # Announce the automatic browser in plain words instead of its raw digest, and only once.
        if message == f"Downloading {automatic.IMAGE}...":
            person.show("Downloading the automatic browser. It needs about 4 GB on disk, and this")
            person.show("only happens once. With --manual you use your own browser instead.")
        else:
            person.show(message)

    try:
        sandbox.pull_images(images, tell=tell)
    except sandbox.DownloadError as error:
        if not (names := (empty_in_image or {}).get(error.image)):
            raise
        has = "has" if len(names) == 1 else "have"
        raise SandboxError(
            f"Could not download the image {error.image}. In your compose file, "
            f"{' and '.join(names)} {has} no value there. {sandbox.HOW_TO_GIVE_VALUES}"
        ) from None
    if not options.manual:
        automatic.download_packages()


# --- Messages ---------------------------------------------------------------


def _count(number: int, word: str) -> str:
    return f"{number} {word}" if number == 1 else f"{number} {word}s"


def _sent_sign_up(steps: Iterable[dict]) -> bool:
    """Tell if the browser sent a sign-up form, so an account may already exist."""
    signing_up = False
    for step in steps:
        if "tries" in step:
            signing_up = step["tries"] == "signing up"
        elif signing_up and step.get("sent"):
            return True
    return False


NO_LOGIN = "found no login or sign-up page"
NEED_CODE = "found no login page, but a field for a secret or code that we don't have"
NO_START = "the start page did not open"
BAD_LOGIN = "the app did not accept this --user and --password"
FAILED = "the automatic browser failed"
STOPPED = "the automatic browser stopped"

# Reason -> (non-interactive advice, interactive lines before manual takeover).
LOGIN_ADVICE: dict[str, tuple[str, tuple[str, ...]]] = {
    VERIFY_EMAIL: (
        " Turn off email verification or set a login in --env-file.",
        (
            "No email can arrive in your own browser either. Press Ctrl+C and turn off",
            "email verification or set a login in --env-file.",
        ),
    ),
    CAPTCHA: (
        " Use --manual to sign up in your own browser.",
        ("Please sign up yourself, in your own browser.",),
    ),
    ONLY_ERRORS: (
        " Try again, or use --manual if the app needs more time to start.",
        ("The app may still be starting. Try it in your own browser below, or Ctrl+C.",),
    ),
    EVERY_PAGE_FAILED: (
        " Its last messages can say why. Some apps only accept their own address, and refuse "
        "127.0.0.1. Look for a setting for the names or hosts that are allowed, and add 127.0.0.1 "
        "in a copy of your compose file.",
        (
            "Its last messages can say why. Some apps only accept their own address, and refuse",
            "127.0.0.1. Then press Ctrl+C and look for a setting for the names or hosts that are",
            "allowed, and add 127.0.0.1 in a copy of your compose file. Or try it in your own",
            "browser below.",
        ),
    ),
    # It can be a setup too, so say nothing about a login.
    NOTHING_SENT: (
        " Maybe the page needs more time, or wants something else first. Use --manual to do this "
        "step in your own browser.",
        (
            "Maybe the page needs more time, or wants something else first. Please do this step",
            "yourself, in your own browser.",
        ),
    ),
    # A new run starts with an empty app, so waiting only helps for the one that still runs.
    TOO_MANY_REQUESTS: (
        " Many apps have a setting for this limit. Make it higher for the test, or use --manual to "
        "open the app in your own browser, a bit slower.",
        (
            "Many apps have a setting for this limit. If you want to make it higher for the test,",
            "press Ctrl+C. Or do it yourself, in your own browser. Wait a few minutes first.",
        ),
    ),
    NO_LOGIN: (
        " Use --manual to open it in your own browser.",
        ("Please open it yourself, in your own browser.",),
    ),
    NEED_CODE: (
        " Use --manual to open it in your own browser.",
        ("Please open it yourself, in your own browser.",),
    ),
    NO_START: (
        " Use --manual to open it in your own browser.",
        ("Please open it yourself, in your own browser.",),
    ),
    BAD_LOGIN: (
        " The sandbox starts empty, so an account of your real app is not there. Some apps can "
        "make a first account from a setting in the compose file. Or use --manual to do it in your "
        "own browser.",
        (
            "The sandbox starts empty, so an account of your real app is not there. Some apps can",
            "make a first account from a setting in the compose file. Then press Ctrl+C, add that",
            "setting and check --user. Or do it yourself, in your own browser below.",
        ),
    ),
}
# The same for our own problems. A login has nothing to do with those.
OUR_PROBLEMS = {
    FAILED: (
        f" That is a mistake in unlatched, not in your login. Please report it with {NAME}, at "
        f"{REPORT_HERE}. You can still use --manual.",
        (
            f"That is a mistake in unlatched, not in your login. Please report it with {NAME}, at",
            f"{REPORT_HERE}.",
            "You can still go on yourself, in your own browser below.",
        ),
    ),
    STOPPED: (
        " Try again, or use --manual to do it in your own browser.",
        ("Please do it yourself, in your own browser, or Ctrl+C and try again.",),
    ),
}
DEFAULT_ADVICE = (
    " The sandbox starts empty, so an account of your real app is not there. Does the app always "
    "start with the same login? That is often in its documentation. Pass it with --user and "
    "--password. Some apps can make a first account from a setting in the compose file. Or use "
    "--manual.",
    (
        "The sandbox starts empty, so an account of your real app is not there. Does the app",
        "always start with the same login? That is often in its documentation. Then press Ctrl+C",
        "and run again with --user and --password. Some apps can make a first account from a",
        "setting in the compose file. Or do it yourself, in your own browser below.",
    ),
)


def _advice_for(why: str, *, other_port: bool = False, has_login: bool = False):
    """Look up both non-interactive and interactive advice from one table."""
    if other_port:
        return "", ()
    for reason, advice in (LOGIN_ADVICE | OUR_PROBLEMS).items():
        if why == reason or why.startswith((f"{reason}.", f"{reason},", f"{reason}:")):
            return advice
    return LOGIN_ADVICE[BAD_LOGIN] if has_login else DEFAULT_ADVICE


def _cannot_enter_advice(why: str, *, other_port: bool, has_login: bool) -> str:
    return _advice_for(why, other_port=other_port, has_login=has_login)[0]


def _show_cannot_enter(
    person: Person,
    problem: CannotEnter,
    browser: AutomaticBrowser,
    missing: str = "",
    *,
    has_login: bool,
) -> None:
    """Explain why the browser stopped and what to do next, before manual takeover."""
    why = str(problem)
    person.show(f"\nThe automatic browser could not get in: {why}.")
    if missing:
        person.show(missing)
    for line in _advice_for(why, other_port=problem.other_port, has_login=has_login)[1]:
        person.show(line)
    if _sent_sign_up(getattr(browser, "steps", ())):
        person.show(f"If your account already exists, try {browser.user} with {browser.password}")


def _show_other_place(person: Person, own: str) -> None:
    person.show(f"Careful: this app can send your browser to {own}. That is not")
    person.show("the sandbox, and it can be your real app.")


def _explain_failure(
    person: Person,
    run_id: str,
    changes: list[Change],
    only: list[str] | None = None,
    blank_variables: Iterable[str] = (),
    has_values: bool = False,  # the user gave test values
    error: str = "",  # what Docker said
    stopped: Iterable[str] = (),  # the parts that stopped, if we know that
    gave_up_on: Iterable[str] = (),  # the ones of those that another part waited for
    refused_by: Container[str] = (),  # the parts that Docker could not start
    silent: str = "",  # the part that runs, but never answered
) -> None:
    if has_values:  # so these are not missing, whatever the log says
        changes = [c for c in changes if c.key != "env_file"]
    logs = sandbox.app_logs(run_id, only=only)
    person.show(f"\nThe last messages from the app:\n{logs}")
    fits, cause = sandbox.causes_in_log(logs, changes), sandbox.likely_cause(logs, changes)
    refused = re.findall(r"Error response from daemon: (.+)", error)
    if stopped := only or list(stopped):
        # Another part can have a harmless "not found" in its log. And if this log doesn't say what
        # is wrong, only the power that we took away is still a good guess.
        logs = sandbox.app_logs(run_id, only=stopped)
        own = [c for c in changes if c.service in stopped]
        fits = sandbox.causes_in_log(logs, own)
        cause = next(iter([*fits, *(c for c in own if c.host_power)]), None)
    elif refused:
        cause = next(iter(fits), None)  # that part never ran, so the first change is no hint
    # Without the network of the computer, "only this computer" is only its own container. That fits
    # better than a file, but not better than a setting that the log asks for.
    networks = (c for c in changes if c.service == silent and c.key == "network_mode")
    network = None if stopped else next((c for c in networks if c.host_power), None)
    if network and all(c.key in ("volumes", "configs") for c in fits):
        fits, cause = [], network
    blank = list(blank_variables)
    # Names such as DEBUG and HOST are normal words in a log, so the line has to say what is wrong.
    wrong = re.compile(
        r"missing|empty|undefined|unset|required|not (set|defined)|must|no value", re.I
    )
    lines = [line for line in logs.splitlines() if wrong.search(line)]
    # Match whole variable names only, so `PORT` does not match `IMPORT` or `DB` match `DBG`. And
    # `[DEBUG]` is the kind of message.
    named = [n for n in blank if re.search(rf"(?<!\[)\b{re.escape(n)}\b", "\n".join(lines))]
    env_file = next((c for c in changes if c.key == "env_file"), None)
    if gave_up_on:
        names = ", ".join(gave_up_on)
        person.show(f"\nService `{names}` stopped. Another part only starts if that one")
        person.show("is healthy, so Docker gave up.")
    if mount := sandbox.refused_mount(error, changes, refused_by):
        person.show(f"\nLikely cause: {mount.service}  {mount.key}: {mount.what}")
        person.show("The app has a file there, and Docker can't put our empty folder in its place.")
        person.show("Try it with a copy of your compose file without this mount.")
        return
    if refused:
        person.show(f"\nDocker refused to start it: {one_line(refused[-1])}")
    if named and not fits:
        person.show(
            f"\nLikely cause: variables without a value ({', '.join(named)}). "
            "Pass test values with --env-file."
        )
    elif cause:
        person.show(f"\nLikely cause: {cause.service}  {cause.key}: {cause.what}")
        if cause is network:
            person.show("The app runs, but nothing answers. Without the network of your computer,")
            person.show("it may only listen inside its own container (on 127.0.0.1), and unlatched")
            person.show("can't test it like that. If the app has a setting for the address where")
            person.show("it listens, try 0.0.0.0 there, in a copy of your compose file. Use that")
            person.show("copy only for this test: in your real app, it can let others in.")
        if env_file:
            also = "" if cause.key == "env_file" else " also"
            person.show(f"The app{also} did not get the values of its env_file.")
            person.show(sandbox.HOW_TO_GIVE_VALUES)
    else:
        if blank:
            person.show(
                f"\nThese variables have no value: {', '.join(blank)}. "
                "If the app needs them, pass test values with --env-file."
            )
        if env_file:
            person.show("\nThe app did not get the values of its env_file.")
            person.show(sandbox.HOW_TO_GIVE_VALUES)


def _show_tunnel(person: Person, port: int) -> None:
    connection = os.environ.get("SSH_CONNECTION", "")
    command = tunnel_command(connection, getpass.getuser(), port)
    if command:
        server = connection.split()[2]
        person.show(
            "\nYou are connected over SSH, so this address only works on the server. To open"
        )
        person.show(
            "it on your own computer, run this there in a second terminal and leave it open:"
        )
        person.show(f"\n  {command}\n")
        person.show(f"If {server} doesn't connect, replace it with the address you use for SSH.\n")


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


@contextlib.contextmanager
def stoppable():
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


def clean_up(run_id: str) -> None:
    ignore_signals()
    sandbox.cleanup(run_id)
