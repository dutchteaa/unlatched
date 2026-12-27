"""Turn the results into a report for the terminal, Markdown and JSON."""

import json
import os
import re
import shutil
import tempfile
import textwrap
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field, fields, is_dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from unlatched.automatic import COMMON_LOGINS, StrangerCheck
from unlatched.browser import REFUSED, UNCLEAR
from unlatched.classify import Result, Verdict, is_secret
from unlatched.compare import FORMAT, Check, Comparison, Page
from unlatched.compose import NOT_A_WEBSITE, Change, one_line, only_docker_knows
from unlatched.record import CHANGES, LIVE, Contacted, split_address
from unlatched.replay import (
    APP_REFUSES,
    COPY_THIS,
    OUR_PASSWORD,
    UNREADABLE,
    Believed,
    ListingCheck,
    LoggedOutCheck,
    LoginHeaderCheck,
    LogoutCheck,
    OtherAccountCheck,
    WellKnownCheck,
    private_passwords,
    without_credentials,
)
from unlatched.well_known import KINDS, Kind

SHOWN = 10  # addresses per finding in the terminal

LEAK = (
    "Anyone can read this without logging in",
    "The answer contains the text we saved in the app while logged in, so other private data is "
    "probably readable too. Some apps make new things public unless you choose otherwise. Is that "
    "what you want? Then you can ignore this.",
)
# The same, if there are only pictures. Many apps show those to everyone on purpose.
OPEN_PICTURE = (
    LEAK[0],
    "The answer is a picture with the text that we saved in the app while logged in. It may be "
    "meant for everyone, such as a logo or a profile picture. But other pictures that you upload "
    "are probably readable too. Is that what you want? Then you can ignore this.",
)
SECRET_LINK = (
    "Anyone with the link can read this without logging in",
    "The address contains a long random code, so it is hard to guess. That is normal for share "
    "links and feeds. But links also end up in browser history, logs and chats, so check that this "
    "one is meant to work without a login.",
)
SECRET_PICTURE = (
    SECRET_LINK[0],
    "This is a picture, and its address contains a long random code, so it is hard to guess. It "
    "may be meant for others, such as a profile picture. But other pictures that you upload can "
    "work the same way, and links also end up in browser history, logs and chats. Is that what you "
    "want? Then you can ignore this.",
)
OPEN_PAGE = (
    "Answers without a login",
    "This may be meant for everyone. Open it in a private window and decide whether everyone may "
    "see it.",
)
# The same, if it is only pictures, or if we know that our test text was not in any of them.
LOGO = (OPEN_PAGE[0], OPEN_PAGE[1].replace("everyone.", "everyone, such as a logo.", 1))
WITHOUT_TEXT = (
    OPEN_PAGE[0],
    "Our test text was not in this, so it may be meant for everyone. But it can still have "
    "something private in it. Open it in a private window and decide whether everyone may see it.",
)
OUR_LISTING = (
    "Anyone can list the uploaded files",
    "The app shows a list of files in this folder, including the one we uploaded. That makes "
    "private files easy to find.",
)
LISTING = (
    "Shows a list of files",
    "Anyone can see which files are in this folder. Check that nothing private is in it.",
)
OLD_SESSION = (
    "You stay logged in after logging out",
    "The app still accepts the old session after a logout. If someone copied it, for example on a "
    "shared computer, logging out does not stop them.",
)

COPY_HEADERS = (
    "press F12 in your browser, open Network and look for a request that has all these headers. "
    "Copy the whole value of each one."
)
# In a report, `COPY_THIS` is only in the commands of these checks.
FILL_IN = {
    Check.LOGOUT: f"To fill in this command, before you log out: {COPY_HEADERS}",
    Check.OTHER_ACCOUNT: f"To fill in this command, log in with the other account. Then "
    f"{COPY_HEADERS}",
}
FILL_IN[Check.SHARING] = FILL_IN[Check.OTHER_ACCOUNT]
ALL_COOKIES = (
    "The browser sent more than one cookie, and the app can need them all. To fill in this "
    "command, before you log out: press F12 in your browser, open Network and look for a request "
    "with a Cookie header. Copy the whole value."
)

KNOWN_LOGIN = (
    "Anyone can log in with a well-known name and password",
    "This is one of the first logins that people try on an app they find. Change the password "
    "before you open the app to others. If it is in your compose file, change it there too.",
)
LOGIN_HEADER = (
    "Anyone can say that they are you",
    "The app believes a line in the request that says who is asking. That is made for a login page "
    "in front of the app, such as a reverse proxy. But everyone who can open this port can send "
    "that line too. Make sure that only the proxy can reach the app, or turn this setting off.",
)
LOCAL_HEADER = (
    "Anyone can pretend to be on this computer",
    "The app asks for no login if a request seems to come from the computer that it runs on, and "
    "it believes a line in the request that says so. That line is made for a reverse proxy, but "
    "everyone who can open this port can send it too. Make sure that only the proxy can reach the "
    "app, or turn this setting off.",
)
OPEN_SIGN_UP = (
    "Strangers can create an account",
    "Not only the first visitor can make an account, but everyone who finds the app. That is fine "
    "if it is meant for others. If it is only for you, look for a setting that turns this off.",
)
WITHOUT_LOGIN = "we found no login"
OPEN_APP = (
    "Anyone can use this app without logging in",
    "We found no login. A visitor saved something, and another visitor could see it. Many apps are "
    "made for use at home, and work this way on purpose. But then everyone who can reach the app "
    "can see what is saved in it without a login. So before you open it to others, put a login in "
    "front of it.",
)
TURN_ON = " One page has a field for a password. Maybe you can turn a login on there."
OTHER_ACCOUNT = (
    "Other accounts can open your private pages",
    "The app checks if someone is logged in, but not who that is. Everyone with an account can "
    "read this by trying addresses, also when the app doesn't show them a link.",
)
OTHER_ACCOUNT_LINK = (
    "Other accounts with the link can open your private pages",
    "The app checks if someone is logged in, but not who that is. The address contains a long "
    "random code, so it is hard to guess, but links also end up in browser history and chats.",
)
OTHER_ACCOUNT_PICTURE = (
    OTHER_ACCOUNT[0],
    "The second account could open a picture of the first one. It may be meant for others, such as "
    "a profile picture. But other pictures that you upload can be open to every account too. Is "
    "that what you want? Then you can ignore this.",
)
OTHER_ACCOUNT_PICTURE_LINK = (OTHER_ACCOUNT_LINK[0], OTHER_ACCOUNT_PICTURE[1])
SHARED = (
    "Every account can see what the others make",
    "A second account came across what the first one saved, just by looking around. That is how a "
    "wiki or a family photo album should work. If you expected your own things to be private, look "
    "for a setting before you give others an account.",
)
WELL_KNOWN = {
    Kind.SOURCE: (
        "Anyone can read the source code or settings",
        "This should never be open. Automatic scanners ask every new server on the internet for "
        "this address, because the answer often leads to passwords and keys.",
    ),
    Kind.NUMBERS: (
        "Anyone can see numbers about the server",
        "This is made for monitoring tools. It can show how much the app is used and which "
        "software it runs. That can be fine at home, but close it before you open the app to the "
        "internet.",
    ),
    Kind.INSIDE: (
        "Anyone can look inside the app",
        "This page is made for developers. It can show settings or memory of the app, and "
        "scanners know the address. Look for a setting that turns it off.",
    ),
    Kind.API: (
        "Anyone can read the description of the API",
        "It lists the addresses of the app, but not your data. That is often on purpose, so other "
        "programs can work with the app.",
    ),
}
# What we call a problem if the address is too long and random to guess.
WITH_LINK = {LEAK: SECRET_LINK, OTHER_ACCOUNT: OTHER_ACCOUNT_LINK}
# What we say if all addresses of a problem are pictures.
OF_PICTURES = {
    LEAK: OPEN_PICTURE,
    SECRET_LINK: SECRET_PICTURE,
    OPEN_PAGE: LOGO,
    OTHER_ACCOUNT: OTHER_ACCOUNT_PICTURE,
    OTHER_ACCOUNT_LINK: OTHER_ACCOUNT_PICTURE_LINK,
}


# For `curl`, `[1-9]` is nine addresses, and `/a/../b` is `/b`.
CHANGED_BY_CURL = re.compile(r"[][{}]|/(\.|%2e){1,2}([/?#]|$)", re.IGNORECASE)


def _quote(text: str) -> str:
    """Quote a text for a shell. In fish, a backslash also means something between single quotes."""
    if re.fullmatch(r"[\w@%+=:,./-]+", text, re.ASCII):
        return text
    inside = {"'": "'\"'\"'", "\\": "'\"\\\\\"'"}
    return "'" + re.sub(r"['\\]", lambda found: inside[found[0]], text) + "'"


@dataclass(frozen=True)
class Finding:
    verdict: Verdict
    title: str
    why: str
    reason: str
    paths: list[str]
    check: Check
    url: str
    login: str = ""  # the headers that the curl command needs, for example to get in
    steps: str = ""  # what to do in a browser, for what one curl command can't show
    own: str = ""  # the address that the app needs, if it doesn't work on every address
    redirected: bool = False  # it is behind a redirect
    more_cookies: bool = False  # someone can copy the wrong one

    @property
    def curl(self) -> str:
        if self.steps:
            return ""
        part, path = split_address(self.paths[0])
        host = f"-H {_quote(f'Host: {part or self.own}')}" if part or self.own else ""
        # Not with a `Host`: that app can send you to its own address, and there it is the live app.
        follow = "-L" if self.redirected and not host else ""
        exact = "-g --path-as-is" if CHANGED_BY_CURL.search(path) else ""
        parts = ["curl", follow, exact, _quote(self.url + path), host, self.login]
        return " ".join(filter(None, parts))

    @property
    def fill_in(self) -> str:
        """Where to find the values that we left out of the command, if one is not a session."""
        if COPY_THIS in self.login:
            return FILL_IN[self.check]
        return ALL_COOKIES if self.more_cookies else ""


@dataclass(frozen=True)
class OpenApp:
    """An app where a visitor saved our test text, and another visitor saw it on `page`."""

    page: str
    password_page: str = ""  # has a field for a password, but is no login


@dataclass
class Report:
    app: str
    created: str
    opened_by: str
    findings: list[Finding]
    tested: int
    verdicts: Counter
    skipped: Counter
    logout: str
    logins: str
    login_by_header: str
    sign_up: str
    other_accounts: str
    well_known_addresses: str
    session_ended: bool
    canary_seen: bool
    contacted: Contacted
    untested_ports: list[str] = field(default_factory=list)
    well_known_only_ports: list[str] = field(default_factory=list)  # they only got check 6
    crashed: list[str] = field(default_factory=list)  # parts that stopped with an error
    not_complete: list[str] = field(default_factory=list)  # why a part was not tested
    pages_left: bool = False  # the browser had no time to open every page
    uploads_failed: bool = False  # the app has a field for files, but no file got in
    https: bool = False  # the part that we opened speaks HTTPS itself
    not_loaded: list[str] = field(default_factory=list)  # https addresses the browser can't open
    not_reached: list[str] = field(default_factory=list)  # what the pages ask from a container
    host_power: list[str] = field(default_factory=list)
    pages: list[Page] = field(default_factory=list)  # every address we tested
    closed: set[Check] = field(default_factory=set)  # checks of the whole app that found nothing
    images: list[dict[str, str]] = field(default_factory=list)  # which version of the app this was
    comparison: Comparison | None = None  # with an earlier report
    used: str = ""  # what the automatic browser did in the app
    kept: bool = False  # --keep was passed, so don't tell the user to pass it
    same_for_everyone: int = 0  # protected pages that don't change with a login

    @property
    def found(self) -> bool:
        """Tell if there is something to look at. After a comparison, that is only what is new."""
        return bool(self.comparison.new if self.comparison else self.findings)

    @property
    def too_little(self) -> bool:
        """Tell if nothing behind the start page was tested. Files of the app don't count."""
        private = {v.value for v in (Verdict.PROTECTED, Verdict.REVIEW, Verdict.CONFIRMED)}
        return not any(
            page.check == Check.LOGGED_OUT and page.path != "/" and page.result in private
            for page in self.pages
        )

    @property
    def private_pages(self) -> int:
        """Count the pages that change with a login. Not the empty frame of an app."""
        private = (Verdict.PROTECTED, Verdict.REVIEW, Verdict.CONFIRMED)
        return sum(self.verdicts[verdict] for verdict in private) - self.same_for_everyone

    @property
    def nothing_private(self) -> bool:
        """Tell if a login changed nothing on all protected pages. Then we never saw their data."""
        return bool(self.same_for_everyone and not self.private_pages)

    @property
    def incomplete(self) -> bool:
        """Tell if a script may not take this for a clean result."""
        nothing = self.too_little or self.nothing_private
        return bool(nothing or self.crashed or self.not_loaded or self.not_complete)

    @property
    def confirmed(self) -> bool:
        return any(f.verdict == Verdict.CONFIRMED for f in self.findings)

    @property
    def without_login(self) -> bool:
        return any(f.check == Check.OPEN_APP for f in self.findings)


# Findings that anyone can use from outside come before those that need an account or session.
FINDING_ORDER = {
    Check.LOGGED_OUT: 0,
    Check.OPEN_APP: 0,  # never together with the one above
    Check.WELL_KNOWN: 1,
    Check.LOGIN: 2,
    Check.LOGIN_HEADER: 3,
    Check.LOCAL_HEADER: 4,
    Check.LISTING: 5,
    Check.SIGN_UP: 6,
    Check.OTHER_ACCOUNT: 7,
    Check.LOGOUT: 8,
    Check.SHARING: 9,
}


def build_report(
    *,
    app: str,
    url: str,
    logged_out: LoggedOutCheck,
    listings: ListingCheck,
    logout: LogoutCheck,
    changes: list[Change],
    opened_by: str,
    canary_seen: bool,
    stranger: StrangerCheck,
    others: OtherAccountCheck,
    well_known: WellKnownCheck,
    login_headers: LoginHeaderCheck,
    contacted: Contacted,
    untested_ports: list[str],
    well_known_only_ports: list[str],
    images: list[dict[str, str]],
    crashed: list[str],
    not_complete: Iterable[str] = (),
    pages_left: bool = False,
    uploads_failed: bool = False,
    https: Iterable[str] = (),
    not_loaded: Iterable[str] = (),
    not_reached: Iterable[str] = (),
    own: str = "",
    setup_code: str = "",
    passwords: Iterable[str] = (),
    used: str = "",
    open_app: OpenApp | None = None,
    kept: bool = False,
) -> Report:
    # `passwords` already passed `private_passwords` with recorded addresses. An app chooses its own
    # setup code, also one that looks like an address.
    codes = {password: "<your-password>" for password in passwords if password}
    if setup_code and not setup_code.lower().startswith(("/", "http")):
        codes[setup_code] = "<setup-code>"
    stranger = _hide(stranger, codes)
    login = _other_login(others.credential)

    def hidden(found):
        # Take out the secrets before we quote these, because nothing changes them later.
        needs = tuple((n, _hide(v, codes, field="path")) for n, v in found.needs)
        return replace(found, needs=needs)

    results = [hidden(r) for r in logged_out.results]
    by_address = [hidden(r) for r in others.results if r.verdict == Verdict.CONFIRMED]
    shared = [hidden(r) for r in others.results if r.verdict == Verdict.REVIEW]
    findings = [
        *_group(Check.LOGGED_OUT, results, url, LEAK, OPEN_PAGE, saved=canary_seen),
        *_group(Check.LISTING, listings.results, url, OUR_LISTING, LISTING),
        *_group(Check.OTHER_ACCOUNT, by_address, url, OTHER_ACCOUNT, OTHER_ACCOUNT, login),
        *_group(Check.SHARING, shared, url, SHARED, SHARED, login),
    ]
    for kind, text in WELL_KNOWN.items():
        open_now = [r for r in well_known.results if KINDS[split_address(r.path)[1]] == kind]
        findings += _group(Check.WELL_KNOWN, open_now, url, text, text)
    if logout.still_open:
        reason = f"{len(logout.still_open)} of {logout.tested} private pages still open"
        if logout.token_expires:
            reason += f", {_expiry(logout.token_expires)}"
        secret = "login-token" if logout.credential == "Authorization" else "session-cookie"
        login = f"-H '{logout.credential}: <your-{secret}>'"
        login = " ".join([*_as_options(hidden(logout).needs), login])
        old_session = (*OLD_SESSION, reason, logout.still_open, Check.LOGOUT, url, login)
        more = logout.more_cookies
        findings.append(Finding(Verdict.CONFIRMED, *old_session, more_cookies=more))
    findings += _as_a_stranger(stranger, url, own, https)
    if open_app:
        # Never confirmed: many apps are meant to work that way, and there can be a login after all.
        page, password_page = (
            _hide(without_credentials(address, secrets=set()), codes, field="path")
            for address in (open_app.page, open_app.password_page)
        )
        title, about = OPEN_APP
        reason = "a second visitor saw our test text on this page"
        if password_page:
            about += TURN_ON
            reason += f", and the field for a password is on {password_page}"
        steps = f"{_place(page, url, own, https)} in a private window"
        if logged_out.canary:
            steps += f" and look for {logged_out.canary}"
        found = (title, about, reason, [page], Check.OPEN_APP, url)
        findings.append(Finding(Verdict.REVIEW, *found, steps=steps))
    if login_headers.user:
        headers = [(name, _hide(value, codes)) for name, value in login_headers.user.headers]
        user = replace(login_headers.user, headers=headers)
        findings.append(_by_header(Check.LOGIN_HEADER, user, url, LOGIN_HEADER))
    if login_headers.place:
        findings.append(_by_header(Check.LOCAL_HEADER, login_headers.place, url, LOCAL_HEADER))
    findings = [replace(finding, own=own) for finding in findings]
    findings.sort(key=lambda f: (f.verdict != Verdict.CONFIRMED, FINDING_ORDER.get(f.check, 99)))

    skipped = Counter(logged_out.skipped)
    skipped.update(r.reason for r in logged_out.results if r.verdict == Verdict.SKIPPED)
    verdicts = Counter(r.verdict for r in logged_out.results if r.verdict != Verdict.SKIPPED)
    if logout.not_tested:
        after = f"not tested: {logout.not_tested}"
    elif logout.still_open:
        after = "the old session still works"
    else:
        pages = "page" if logout.tested == 1 else "pages"
        after = f"the old session stopped working ({logout.tested} {pages} tested)"
    logins = f"none of the {stranger.tried} we tried works"
    if stranger.tried == 1:
        logins = "the only one that we could try does not work"
    report = Report(
        app=app,
        created=f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC",
        opened_by=opened_by,
        findings=findings,
        tested=verdicts.total() + len(listings.results),
        verdicts=verdicts,
        skipped=skipped,
        logout=after,
        logins=(f"{stranger.login} works" if stranger.login else stranger.no_login) or logins,
        login_by_header=_login_by_header(login_headers),
        sign_up=stranger.sign_up or stranger.no_sign_up,
        other_accounts=_other_accounts(others),
        well_known_addresses=_well_known(well_known),
        session_ended=logged_out.session_ended,
        canary_seen=canary_seen,
        contacted=contacted,
        untested_ports=untested_ports,
        well_known_only_ports=well_known_only_ports,
        crashed=crashed,
        not_complete=[*not_complete],
        pages_left=pages_left,
        uploads_failed=uploads_failed,
        https=url.removeprefix("http://") in https,
        not_loaded=[*not_loaded],
        not_reached=[*not_reached],
        host_power=[f"{c.service}: {c.key}" for c in changes if c.host_power],
        pages=[
            *_pages(Check.LOGGED_OUT, logged_out.results),
            *_pages(Check.LISTING, listings.results, listings.closed),
            *_pages(Check.OTHER_ACCOUNT, others.results, others.closed),
            *_pages(Check.WELL_KNOWN, well_known.results, well_known.closed),
        ],
        closed=_closed(
            logged_out,
            logout,
            stranger,
            others,
            login_headers,
            not_complete=not_complete,
            crashed=crashed,
        ),
        images=images,
        used=used,
        kept=kept,
        same_for_everyone=sum(r.for_everyone for r in logged_out.results),
    )
    return _hide(report, codes, finished=FINISHED)


ADDRESSES = {"path", "paths", "sign_up_page", "login_page", "not_loaded", "not_reached"}
ALWAYS_OURS = {"title", "why"}
# Commands, steps and our own address. The secrets are already out of their parts. An app can choose
# a secret such as our own quotes, and without those a shell would run what comes after them.
FINISHED = {"login", "steps", "url", "own"}


def _hide(value, secrets: dict[str, str], finished: Iterable[str] = (), field: str = ""):
    """Take out the secrets, which can be anywhere in an address.

    An app can choose a code such as `without`. Other texts have sentences of ours in them, so there
    we only look for the ones that are not a normal word.
    """
    patterns = {s: (_written(s), name) for s, name in secrets.items()}
    ours = [(OUR_PASSWORD, "<your-password>")]
    clear = private_passwords(("", s) for s in secrets)

    def change(text: str, field: str) -> str:
        if field in ALWAYS_OURS or field in finished:
            return text
        wanted = secrets if field in ADDRESSES else clear
        return _without_secrets(text, [patterns[s] for s in wanted] + ours)

    return _change_texts(value, change, field)


def _change_texts(value, change: Callable[[str, str], str], field: str = ""):
    """Change every text in the report, also in the parts that someone adds later.

    `change` gets the text and the name of the field that it is in.
    """
    if type(value) is str:
        return change(value, field)
    if isinstance(value, list | set):
        return type(value)(_change_texts(part, change, field) for part in value)
    if isinstance(value, dict):
        pairs = {
            _change_texts(k, change, field): _change_texts(v, change, field)
            for k, v in value.items()
        }
        return type(value)(pairs)
    if is_dataclass(value):
        parts = {
            f.name: _change_texts(getattr(value, f.name), change, f.name) for f in fields(value)
        }
        return replace(value, **parts)
    return value


def _without_secrets(text: str, secrets: list[tuple[re.Pattern, str]]) -> str:
    """Take out the setup code and passwords, because an app can use those anywhere.

    They are often a part of an address, and not only a parameter.
    """
    for written, name in secrets:
        text = written.sub(name, text)
    return text


def _written(secret: str) -> re.Pattern:
    """Match a text in every way that an address can have it. A browser only escapes some of it."""

    def forms(character: str) -> str:
        escaped = "".join(f"%{byte:02x}" for byte in character.encode())
        return f"(?:{re.escape(character)}|(?i:{escaped}){'|[+]' if character == ' ' else ''})"

    return re.compile("".join(map(forms, secret)))


def _pages(check: Check, results: list[Result], closed: Iterable[str] = ()) -> list[Page]:
    """List what one check tested. Skipped is not tested."""
    tested = [(r.path, r.verdict) for r in results if r.verdict != Verdict.SKIPPED]
    tested += [(path, Verdict.PROTECTED) for path in closed]
    return [Page(check, path, verdict.value) for path, verdict in tested]


def _closed(
    logged_out: LoggedOutCheck,
    logout: LogoutCheck,
    stranger: StrangerCheck,
    others: OtherAccountCheck,
    headers: LoginHeaderCheck,
    *,
    not_complete: Iterable[str] = (),
    crashed: Iterable[str] = (),
) -> set[Check]:
    """List the checks of the whole app that really asked everything, and found nothing."""
    missed = set(not_complete)
    if APP_REFUSES in missed:
        # If the app started refusing everything with 403, nothing is proven closed.
        return set()
    readable = UNREADABLE not in missed
    running = not crashed
    asked_all = headers.tried and not headers.unanswered and readable and running
    closed = {
        # If the session ended by itself or a part crashed, the logout did not close it.
        Check.LOGOUT: logout.tested
        and running
        and not (logout.still_open or logout.unanswered or logged_out.session_ended),
        # Only if we tried them all. The one that worked last time can be the last one. If every
        # login works, `no_login` says that.
        Check.LOGIN: not (stranger.login or stranger.no_login)
        and stranger.tried >= len(COMMON_LOGINS),
        # Only if it was refused. Not finding the page can be our own mistake.
        Check.SIGN_UP: stranger.no_sign_up == REFUSED,
        Check.SHARING: others.tested
        and readable
        and running
        and not (others.results or others.unanswered),
        # Only with our own name. That can be the only one that works.
        Check.LOGIN_HEADER: asked_all and not headers.user and not headers.only_admin,
        Check.LOCAL_HEADER: asked_all and not headers.place,
        # Only if our test text was behind a login, and nothing with it was open.
        Check.OPEN_APP: (headers.tried or others.tested)
        and running
        and not any(r.verdict == Verdict.CONFIRMED for r in logged_out.results),
    }
    return {check for check, is_closed in closed.items() if is_closed}


START_YOURSELF = "start the app yourself"


def _place(page: str, url: str, own: str, https: Iterable[str]) -> str:
    """Say how to open this page, for the steps of a finding."""
    part, path = split_address(page)
    if not part and not own:
        return f"open {url}{path}"
    # In the user's own browser, the sandbox can't be on the address of the app itself.
    scheme = "https" if (part or own) in https else "http"
    return f"{START_YOURSELF}, open {scheme}://{part or own}{path}"


def _as_a_stranger(
    stranger: StrangerCheck, url: str, own: str, https: Iterable[str]
) -> list[Finding]:
    """A form can't be sent with one curl command, so these say what to do in a browser."""
    findings = []
    if stranger.login:
        page = without_credentials(stranger.login_page, secrets=set())
        place = _place(page, url, own, https)
        steps = f"{place} in a private window and log in with {stranger.login}"
        reason = f"{stranger.login} works"
        known_login = (*KNOWN_LOGIN, reason, [page], Check.LOGIN, url)
        findings.append(Finding(Verdict.CONFIRMED, *known_login, steps=steps))
    if stranger.sign_up:
        # Never confirmed: it is how many apps are meant to work, and only the user can tell.
        page = without_credentials(stranger.sign_up_page, secrets=set())
        place = _place(page, url, own, https)
        steps = f"{place} in a private window and make up a name and password"
        sign_up = (*OPEN_SIGN_UP, stranger.sign_up, [page], Check.SIGN_UP, url)
        findings.append(Finding(Verdict.REVIEW, *sign_up, steps=steps))
    return findings


def _by_header(check: Check, believed: Believed, url: str, text: tuple[str, str]) -> Finding:
    lines = [f"{name}: {value}" for name, value in believed.headers]
    reason = f"private pages with our test text open with {', '.join(lines)}"
    extra = " ".join(f"-H {_quote(line)}" for line in lines)
    return Finding(Verdict.CONFIRMED, *text, reason, believed.paths, check, url, extra)


def _login_by_header(check: LoginHeaderCheck) -> str:
    if check.not_tested:
        return f"not tested: {check.not_tested}"
    works = [
        " + ".join(name for name, _ in believed.headers)
        for believed in (check.user, check.place)
        if believed
    ]
    if works:
        return f"works with {' and '.join(works)}"
    # With --manual, we don't know the name of the account.
    return "not accepted" + (" for admin, the only name that we tried" if check.only_admin else "")


def _other_login(credential: str) -> str:
    secret = "login-token" if credential == "Authorization" else "session-cookie"
    return f"-H '{credential}: <{secret}-of-another-account>'"


def _other_accounts(others: OtherAccountCheck) -> str:
    if others.not_tested:
        return f"not tested: {others.not_tested}"
    pages = f"of the {others.tested} private pages with our test text"
    if others.results:
        return f"could open {len(others.results)} {pages}"
    return f"could not open any {pages}"


def _well_known(check: WellKnownCheck) -> str:
    if not check.asked:
        return "not tested"
    if not check.results:
        return f"none of the {check.asked} answered"
    return f"{len(check.results)} of the {check.asked} are open"


def _group(
    check: Check,
    results: list[Result],
    url: str,
    confirmed: tuple,
    review: tuple,
    login: str = "",
    saved: bool = False,  # our test text is somewhere in the app
) -> list[Finding]:
    """Put pages with the same problem together, so ten pages don't look like ten problems."""
    groups: dict[tuple[Verdict, tuple, str, bool, tuple], list[Result]] = {}
    for result in results:
        if result.verdict == Verdict.CONFIRMED:
            with_link = WITH_LINK.get(confirmed)
            text = with_link if with_link and is_secret(result.path) else confirmed
        elif result.verdict == Verdict.REVIEW:
            text = review
        else:
            continue
        # With a `login`, only the first page of a finding has them, see `check_other_account`.
        needs = () if login else result.needs
        group = (result.verdict, text, result.reason, result.redirected, needs)
        groups.setdefault(group, []).append(result)
    findings = []
    for (verdict, text, reason, redirected, _), pages in groups.items():
        needed = " ".join(filter(None, [*_as_options(pages[0].needs), login]))
        text = _that_fits(text, pages, saved)
        paths = list(dict.fromkeys(page.path for page in pages))
        findings.append(
            Finding(verdict, *text, reason, paths, check, url, needed, redirected=redirected)
        )
    return findings


def _as_options(headers: Iterable[tuple[str, str]]) -> list[str]:
    return [f"-H {_quote(f'{name}: {value}')}" for name, value in headers]


def _that_fits(text: tuple, pages: list[Result], saved: bool) -> tuple:
    """Return this text, or one that says more if that is true for all of these pages."""
    if all(page.picture for page in pages):
        return OF_PICTURES.get(text, text)
    if text == OPEN_PAGE and saved and all(page.without_text for page in pages):
        return WITHOUT_TEXT
    return text


def _expiry(expires: float) -> str:
    minutes = round((expires - datetime.now(UTC).timestamp()) / 60)
    if 0 < minutes <= 120:
        return f"probably until the token expires in {minutes} minutes"
    date = datetime.fromtimestamp(expires, UTC)
    return f"probably until the token expires on {date:%Y-%m-%d %H:%M} UTC"


# --- Text that all formats share --------------------------------------------


def _conclusion(report: Report) -> str:
    if report.tested == 0 and not report.findings:
        return "Nothing was tested, so this says nothing about the app."
    if report.crashed and not report.findings:
        return "A part of the app stopped with an error, so this says nothing about the app."
    if report.too_little and not report.findings:
        return "Too little was tested, so this says nothing about the app."
    if report.nothing_private and not report.findings:
        return (
            "Nothing private was tested, because every protected page is the same with and without "
            "a login. So this says nothing about the app."
        )
    if report.findings:
        confirmed = sum(f.verdict == Verdict.CONFIRMED for f in report.findings)
        review = len(report.findings) - confirmed
        word = "finding" if confirmed == 1 else "findings"
        if report.without_login:
            return (
                f"{confirmed} confirmed {word} and {review} to review. We found no login, so no "
                "private pages were tested. If this app does have a login, use --user and "
                "--password, or --manual."
            )
        asked = "1 request" if report.tested == 1 else f"{report.tested} requests"
        return (
            f"{confirmed} confirmed {word} and {review} to review "
            f"(from {asked} we tested, plus whole-app checks)."
        )
    if report.not_loaded or report.not_complete:
        why = ", and ".join(report.not_complete) or "the browser could not load a part of the pages"
        return (
            f"Nothing found in the {report.tested} requests we tested, but the test is not "
            f"complete: {why}."
        )
    but = []
    # Without it, we can't recognise a leak. Often a form was too unusual for the browser.
    if not report.canary_seen:
        but.append("our test text did not come back on any page that we opened")
    if report.well_known_only_ports:
        but.append(f"we only took a quick look at {_first(report.well_known_only_ports)}")
    # Someone who only reads this line would miss that a login may work.
    but += [
        line[line.index(UNCLEAR) :] for line in (report.logins, report.sign_up) if UNCLEAR in line
    ]
    result = f"Nothing found in the {report.tested} requests we tested"
    return ", but ".join([result, ", and ".join(but)] if but else [result]) + "."


def _first(addresses: list[str]) -> str:
    more = len(addresses) - 3
    return ", ".join(addresses[:3]) + (f" and {more} more" if more > 0 else "")


def _is_not_a_website(port: str) -> bool:
    """Tell if an untested-port line is UDP or a known non-web port such as a database."""
    match = re.search(r" on port (\d+)(/udp)?$", port)
    return bool(match and (match[2] or int(match[1]) in NOT_A_WEBSITE))


def _details(report: Report) -> list[str]:
    tested = ", ".join(f"{count} {verdict.value}" for verdict, count in report.verdicts.items())
    if report.same_for_everyone:
        protected = Verdict.PROTECTED.value
        same = f"{protected} ({report.same_for_everyone} the same for everyone)"
        tested = tested.replace(protected, same)
    skipped = ", ".join(f"{count} {why}" for why, count in report.skipped.items())
    if report.without_login:
        tested = f"{WITHOUT_LOGIN}, so there was nothing to compare with"
    lines = [
        f"Opened by: {report.opened_by}",
        f"Tested without a login: {tested or 'nothing'}",
        f"Skipped: {skipped or 'nothing'}",
        f"After logout: {report.logout}",
        f"Well-known logins: {report.logins}",
        f"Login by header: {report.login_by_header}",
        f"Sign-up as a stranger: {report.sign_up}",
        f"Second account: {report.other_accounts}",
        # Apart from the number of tests. These are easy, and would make a run look more complete.
        f"Well-known addresses: {report.well_known_addresses}",
    ]
    if report.https:
        lines.append(
            "The app speaks HTTPS itself. The sandbox takes care of that, so the commands here "
            "start with http://"
        )
    if report.not_loaded:
        lines.append(
            f"Careful: the pages also load {_first(report.not_loaded)}, and https:// does not work "
            "in the sandbox. So a part of the app may not be tested"
        )
    if inside := [a for a in report.not_reached if only_docker_knows(a)]:
        lines.append(
            f"Careful: the pages also load {_first(inside)}. That is the address of a "
            "container, and your own browser normally can't reach that either. Look in the "
            "settings of the app if it should use another address. We did not test what is there"
        )
    if public := [a for a in report.not_reached if a not in inside]:
        lines.append(
            f"Careful: the pages also load {_first(public)}. That name is in your compose file, "
            "and outside the sandbox it can lead to another place. We did not test what is there"
        )
    if report.not_complete:
        lines.append(
            f"Careful: the test is not complete: {', and '.join(report.not_complete)}. A part of "
            "the app was not tested"
        )
    if report.pages_left:
        lines.append(
            "Careful: the automatic browser stopped clicking around, because the time or the "
            "number of pages for that was up. It did not open every page. With --manual, you can "
            "open more pages yourself"
        )
    if report.uploads_failed:
        lines.append(
            "Careful: the app has a field for files, but every upload failed. So we don't know who "
            "can open uploaded files"
        )
    if report.crashed:
        lines.append(
            f"Careful: {', '.join(report.crashed)} stopped with an error, so pages that need it "
            "may not be tested"
        )
    if report.well_known_only_ports:
        lines.append(
            f"Careful: the compose file also opens {', '.join(report.well_known_only_ports)}, and "
            "we only asked that for the well-known addresses. Use --service and --port to test "
            "another web page"
        )
    if report.untested_ports:
        other = [p for p in report.untested_ports if _is_not_a_website(p)]
        web = [p for p in report.untested_ports if p not in other]
        if web:
            lines.append(
                f"Careful: the compose file also opens {', '.join(web)}, and we did "
                "not test that. Use --service and --port to test another web page"
            )
        if other:
            lines.append(
                f"The compose file also opens {', '.join(other)} "
                "(not a web page, so we did not test that)"
            )
    if report.session_ended:
        lines.append(
            "Careful: the session ended during the test, so some pages may not be tested well"
        )
    if report.skipped[CHANGES] + report.skipped[LIVE] > report.tested:
        lines.append(
            "Careful: this app mostly uses live connections or requests that can change something, "
            "and we don't repeat those. So this run only tested a small part of the app"
        )
    # The number of live requests only tells how long the run took, so it doesn't count here.
    elif report.skipped[LIVE] and report.private_pages <= 2:
        lines.append(
            "Careful: this app uses live connections, which we don't test, and we found at most 2 "
            "private pages. So maybe this run only tested a small part of the app"
        )
    # Without a login, the result says this already.
    if (report.too_little or report.nothing_private) and not report.without_login:
        advice = (
            " With --manual, you can open more pages yourself"
            if report.opened_by == "the automatic browser"
            else ""
        )
        why = "nothing behind the start page of the app was tested"
        if not report.too_little:
            why = (
                "every protected page is the same with and without a login, so nothing private was "
                "tested"
            )
        lines.append(f"Careful: {why}.{advice}")
    if not report.canary_seen:
        advice = (
            " With --manual, you can save it yourself"
            if report.opened_by == "the automatic browser"
            else ""
        )
        lines.append(
            "Careful: our test text did not come back on any page that we opened, so a leak can "
            f"only show up as something to review.{advice}"
        )
    if report.host_power:
        lines.append(
            f"The app asks for power over your machine: {', '.join(report.host_power)}. "
            "We removed that for the test"
        )
    return lines


CONTACTED = "Other servers it tried to contact"
CONTACTED_WHY = (
    "The sandbox has no internet, so nothing was sent. This is often normal, such as a check for "
    "updates. We can't see servers with a fixed address, or what the app only does after a while."
)


def _contacted(report: Report, shown: int | None = None) -> list[str]:
    """List the servers, one line for each container. This is information and never a finding."""

    def names(servers: list[str]) -> str:
        more = len(servers) - shown if shown else 0
        return ", ".join(servers[:shown]) + (f" and {more} more" if more > 0 else "")

    lines = [f"{name}: {names(found)}" for name, found in report.contacted.services.items()]
    if report.contacted.more:
        lines.append("It looked up more names than we write down, so this list is not complete")
    lines = lines or ["The app looked up no names during this test"]
    if report.contacted.pages is None:
        lines.append("pages in your browser: not tested, only the automatic browser can see this")
    else:
        lines.append(f"pages in your browser: {names(report.contacted.pages) or 'none'}")
    return lines


def _comparison(comparison: Comparison) -> str:
    counts = f"{len(comparison.same)} the same, {len(comparison.gone)} gone, "
    counts += f"{len(comparison.not_tested)} not tested this time"
    if comparison.new:
        return f"Compared with {comparison.since}: {len(comparison.new)} new, {counts}"
    return f"Nothing new compared with {comparison.since}: {counts}"


def _app_version(comparison: Comparison) -> str:
    parts = [
        f"{label}: {', '.join(names)}"
        for label, names in (
            ("Updated since then", comparison.updated),
            ("Added since then", comparison.added),
            ("Removed since then", comparison.removed),
        )
        if names
    ]
    return ". ".join(parts) or "This is the same version of the app as then"


def _short_lists(comparison: Comparison) -> list[tuple[str, list[str]]]:
    """List everything that is not new, one line for each finding."""
    lists = (
        ("The same as before", comparison.same),
        ("Gone: we asked for these again, and they are closed now", comparison.gone),
        (
            "Not tested this time: we didn't come across these, so they can still be there",
            comparison.not_tested,
        ),
    )
    return [
        (title, [_one_line(finding) for finding in findings])
        for title, findings in lists
        if findings
    ]


def _one_line(finding) -> str:
    more = len(finding.paths) - 1
    address = finding.paths[0] + (f" and {more} more" if more else "")
    return f"{finding.verdict.value}: {finding.title} ({address})"


NOT_DONE_BEFORE = "The earlier run did not do this test, so it may not be new in the app."
NOT_ASKED_BEFORE = (
    "The earlier run did not test every address of this finding, so it may not be new in the app."
)
PRIVATELY = (
    "Confirmed means that we saw it happen, not that it is a mistake. So first look in the "
    "settings and the documentation of the app: it can be meant to work this way. If it isn't, "
    "please report it privately to the makers of the app. Look for a security policy in their "
    "repository. A public issue would tell everyone before it is fixed."
)
KEEP = "The steps below only work while the sandbox runs."
USE_KEEP = f"{KEEP} Use --keep to leave it on."
NOTHING_FOUND_WHY = (
    "That does not mean there are no bugs: pages we did not open, actions that change data, "
    "live connections, and your own settings were not tested."
)


def _nothing_found(report: Report) -> bool:
    """Tell if the report has a clean 'Nothing found' result that needs a short reminder."""
    return not report.findings and report.tested > 0 and not report.incomplete


def _uses_sandbox(findings: Iterable[Finding]) -> bool:
    """Tell if any finding has a command or address that runs against the sandbox."""
    return any(f.curl or not f.steps.startswith(START_YOURSELF) for f in findings)


# --- Formats ----------------------------------------------------------------

# Each one starts with `one_line`: with a new line in it, a text of the app could look like ours.


def to_text(report: Report) -> str:
    report = _change_texts(report, lambda text, _: one_line(text))
    comparison = report.comparison
    width = _screen_width()
    lines = [_wrap(f"Result: {_conclusion(report)}", width=width)]
    if _nothing_found(report):
        lines.append(_wrap(NOTHING_FOUND_WHY, width=width))
    if comparison:
        lines += [
            _wrap(_comparison(comparison), width=width),
            _wrap(_app_version(comparison), width=width),
        ]
    shown = comparison.new if comparison else report.findings
    if _uses_sandbox(shown):  # before the first command, so nobody tries a closed port
        lines += ["", _wrap(KEEP if report.kept else USE_KEEP, width=width)]
    for finding in shown:
        label = f"NEW, {finding.verdict.name}" if comparison else finding.verdict.name
        lines += [
            "",
            _wrap(f"{label}: {finding.title}", width=width),
            _wrap(finding.why, "  ", width),
            "",
        ]
        if comparison and finding.check in comparison.not_done:
            lines += [_wrap(NOT_DONE_BEFORE, "  ", width), ""]
        elif comparison and comparison.unknown.intersection(finding.paths):
            lines += [_wrap(NOT_ASKED_BEFORE, "  ", width), ""]
        lines.append(_wrap(f"What we saw: {finding.reason}", "  ", width))
        paths = _alike(finding.paths)
        lines += [f"    {path}" for path in paths[:SHOWN]]
        if len(paths) > SHOWN:
            lines.append(f"    and {len(paths) - SHOWN} more")
        if finding.curl:  # on one line, so it can be copied
            lines.append(f"  Try it: {finding.curl}")
            if finding.fill_in:
                lines.append(_wrap(finding.fill_in, "  ", width))
        else:
            lines.append(_wrap(f"Try it: {finding.steps}", "  ", width))
    for title, findings in _short_lists(comparison) if comparison else []:
        lines += [
            "",
            _wrap(f"{title}:", width=width),
            *(_wrap(line, "  ", width) for line in findings),
        ]
    lines += ["", *(_wrap(line, width=width) for line in _details(report))]
    lines += [
        "",
        f"{CONTACTED}:",
        *(_wrap(line, "  ", width) for line in _contacted(report, SHOWN)),
    ]
    lines.append(_wrap(CONTACTED_WHY, width=width))
    if report.confirmed:
        lines += ["", _wrap(PRIVATELY, width=width)]
    return "\n".join(lines)


def _alike(paths: list[str]) -> list[str]:
    """Show a page once if only the values after the `?` differ. The JSON has all of them."""
    groups: dict[tuple, list[str]] = {}
    for path in paths:
        page, _, query = path.partition("?")
        names = tuple(sorted(part.partition("=")[0] for part in query.split("&")))
        groups.setdefault((page, names), []).append(path)
    return [
        first + (f" (and {len(others)} more with other values)" if others else "")
        for first, *others in groups.values()
    ]


def _screen_width() -> int:
    return max(40, min(shutil.get_terminal_size((88, 24)).columns, 88))


def _wrap(text: str, indent: str = "", width: int | None = None) -> str:
    return textwrap.fill(
        text,
        width or _screen_width(),
        initial_indent=indent,
        subsequent_indent=indent,
        break_on_hyphens=False,
        break_long_words=False,
    )


def to_markdown(report: Report) -> str:
    report = _change_texts(report, lambda text, _: one_line(text))
    lines = [f"# unlatched report: {_code(report.app)}", "", _plain(report.created), ""]
    lines += [f"**{_plain(_conclusion(report))}**", ""]
    if _nothing_found(report):
        lines += [NOTHING_FOUND_WHY, ""]
    comparison = report.comparison
    if comparison:
        lines += [_plain(f"{_comparison(comparison)}. {_app_version(comparison)}.")]
        lines += [""]
        for title, findings in [
            ("New", [_one_line(finding) for finding in comparison.new]),
            *_short_lists(comparison),
        ]:
            if findings:
                lines += [f"{title}:", "", *(f"- {_code(line)}" for line in findings), ""]
    if _uses_sandbox(report.findings):
        lines += [KEEP if report.kept else USE_KEEP, ""]
    for finding in report.findings:
        heading = f"## {finding.verdict.value.capitalize()}: {_plain(finding.title)}"
        lines += [heading, "", _plain(finding.why), ""]
        if comparison:
            new_paths = {
                path for new in comparison.new if new.check == finding.check for path in new.paths
            } & set(finding.paths)
            if new_paths and finding.check in comparison.not_done:
                lines += [NOT_DONE_BEFORE, ""]
            elif new_paths & comparison.unknown:
                lines += [NOT_ASKED_BEFORE, ""]
        lines += [f"What we saw: {_code(finding.reason)}", ""]
        lines += [f"- {_code(path)}" for path in finding.paths]
        if finding.curl:
            lines += ["", "```bash", finding.curl, "```", ""]
            if finding.fill_in:
                lines += [finding.fill_in, ""]
        else:
            lines += ["", f"Try it: {_code(finding.steps)}", ""]
    opened_by, *details = _details(report)
    used = [f"In the app: {report.used}"] if report.used else []  # the screen has this already
    details = [opened_by, *used, *details]
    lines += ["## Details", "", *(f"- {_plain(line)}" for line in details), ""]
    lines += [f"## {CONTACTED}", "", *(f"- {_plain(line)}" for line in _contacted(report)), ""]
    lines += [CONTACTED_WHY, ""]
    if report.confirmed:
        lines += [PRIVATELY, ""]
    return "\n".join(lines)


def _code(text: str) -> str:
    # Addresses come from the app. A longer row than any inside keeps the text from ending the code.
    if "`" not in text:
        return f"`{text}`"
    row = "`" * (max(map(len, re.findall("`+", text))) + 1)
    return f"{row} {text} {row}"


def _plain(text: str) -> str:
    """Keep links, bold, pictures and HTML in a text of the app from working."""
    text = re.sub(r"([\\`\[\]<>*_~@#])", r"\\\1", text)
    # GitHub turns bare addresses into clickable links too.
    text = re.sub(r"(?<![a-z0-9])(https?)(://[^\s/]*\.)", r"\1\\\2", text, flags=re.I)
    return re.sub(r"(?<![a-z0-9])(www)(\.[^\s/])", r"\1\\\2", text, flags=re.I)


def to_json(report: Report) -> str:
    report = _change_texts(report, lambda text, _: one_line(text))
    return json.dumps(
        {
            "format": FORMAT,
            "app": report.app,
            "created": report.created,
            "opened_by": report.opened_by,
            "used": report.used,
            "conclusion": _conclusion(report),
            "tested": report.tested,
            "verdicts": {verdict.value: count for verdict, count in report.verdicts.items()},
            "skipped": dict(report.skipped),
            "after_logout": report.logout,
            "well_known_logins": report.logins,
            "login_by_header": report.login_by_header,
            "sign_up": report.sign_up,
            "other_accounts": report.other_accounts,
            "well_known_addresses": report.well_known_addresses,
            "same_for_everyone": report.same_for_everyone,
            "session_ended": report.session_ended,
            "canary_seen": report.canary_seen,
            "contacted": {
                "services": report.contacted.services,
                "pages": report.contacted.pages,
            },
            "more_contacted": report.contacted.more,
            "images": report.images,
            "pages": [asdict(page) for page in report.pages],
            "untested_ports": report.untested_ports,
            "well_known_only_ports": report.well_known_only_ports,
            "crashed": report.crashed,
            "not_complete": report.not_complete,
            "pages_left": report.pages_left,
            "uploads_failed": report.uploads_failed,
            "https": report.https,
            "not_loaded": report.not_loaded,
            "not_reached": report.not_reached,
            "host_power": report.host_power,
            "findings": [
                {
                    "verdict": finding.verdict.value,
                    "check": finding.check,
                    "title": finding.title,
                    "why": finding.why,
                    "reason": finding.reason,
                    "paths": finding.paths,
                    "curl": finding.curl,
                    "steps": finding.steps,
                }
                for finding in report.findings
            ],
        },
        indent=2,
    )


def save_report(report: Report, folder: Path) -> list[Path]:
    """Save the report next to the user's own files, readable only by them."""
    folder.mkdir(parents=True, exist_ok=True)
    files = {"unlatched-report.md": to_markdown, "unlatched-report.json": to_json}
    paths, problems = [], []
    for name, write in files.items():
        try:
            paths.append(save_private(folder / name, write(report) + "\n"))
        except OSError as problem:  # the other one can still work
            problems.append(str(problem))
    if problems:
        saved = [f"Only {path} is saved" for path in paths]
        raise OSError(". ".join(problems + saved))
    return paths


def save_private(path: Path, text: str) -> Path:
    """Save a file that only the user can read, also if there is one with this name already.

    An old file can be open for others, and a link can lead to any other file of the user. So write
    a new file in a folder that nobody else can open, and then put it in the place of the old one.
    """
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        new = Path(folder) / path.name
        # "x" never opens something that is there already, so not a link either.
        opener = {"opener": lambda name, flags: os.open(name, flags, 0o600)}
        # Not in the language settings of the user, because those can't always write everything.
        with open(new, "x", encoding="utf-8", **opener) as file:
            file.write(text)
        return new.replace(path)
