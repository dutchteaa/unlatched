"""Compare with an earlier report: what is new, gone, or just not tested this time.

Nothing here runs the app. The only file it reads is the earlier report.
"""

import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path

from unlatched.automatic import COMMON_LOGINS
from unlatched.browser import shape
from unlatched.classify import Verdict
from unlatched.record import split_address
from unlatched.replay import APP_REFUSES, APP_SILENT, UNREADABLE

FORMAT = 2  # of the JSON report. Raise it when older reports can't be read the same way anymore
# Our own test text (`new_canary`), also if an app writes it a bit differently in an address.
# We know how we make it, so don't guess. A report doesn't always say what its text was.
OUR_TEXT = re.compile(r"unlatched[-_]?[0-9a-f]{8}", re.IGNORECASE)
# Reports from 0.3.0 used this text before `UNREADABLE` replaced it.
OLD_PACKED = "some private pages are packed twice, so we can't look for our text in them"


class Check(StrEnum):
    """Which check a finding comes from. Reports are compared by this, so never change a name."""

    LOGGED_OUT = "without a login"
    LISTING = "folder listing"
    OTHER_ACCOUNT = "other account"
    WELL_KNOWN = "well-known address"
    SHARING = "shared with every account"
    LOGOUT = "logout"
    LOGIN = "well-known login"
    SIGN_UP = "sign-up"
    LOGIN_HEADER = "login by header"
    LOCAL_HEADER = "header with a local address"
    OPEN_APP = "app without a login"


BY_HEADER = {Check.LOGIN_HEADER, Check.LOCAL_HEADER}
# These are one finding for the whole app. The addresses are only examples.
WHOLE_APP = {Check.SHARING, Check.LOGOUT, Check.LOGIN, Check.SIGN_UP, Check.OPEN_APP, *BY_HEADER}


class ReportError(Exception):
    """The earlier report can't be used. The message is shown to the user."""


@dataclass(frozen=True)
class Page:
    """An address that we tested, and what came out."""

    check: Check
    path: str
    result: str


@dataclass(frozen=True)
class OldFinding:
    verdict: Verdict
    title: str
    check: Check
    paths: list[str]


@dataclass(frozen=True)
class OldReport:
    created: str
    findings: list[OldFinding]
    pages: list[Page]
    images: list[dict[str, str]]
    not_done: set[Check]  # checks that the earlier run did not finish


@dataclass(frozen=True)
class Comparison:
    since: str
    new: list = field(default_factory=list)
    same: list = field(default_factory=list)
    gone: list = field(default_factory=list)
    not_tested: list = field(default_factory=list)
    unknown: set[str] = field(default_factory=set)  # new addresses the earlier run did not test
    updated: list[str] = field(default_factory=list)  # services with another image
    not_done: set[Check] = field(default_factory=set)  # checks that the earlier run did not do
    added: list[str] = field(default_factory=list)  # services not in the earlier report
    removed: list[str] = field(default_factory=list)  # services not in this run


# --- Reading the earlier report ---------------------------------------------


def load_report(path: Path) -> OldReport:
    """Read a JSON report, or explain why it can't be compared."""
    wrong = ReportError(
        f"{path} is not a JSON report of unlatched. Use the file `unlatched-report.json`."
    )
    try:
        data = json.loads(path.read_text())
    except OSError as error:
        raise ReportError(f"Can't read {path}: {error}") from error
    except ValueError:
        raise wrong from None
    number = data.get("format") if isinstance(data, dict) else None
    if not isinstance(number, int):
        raise wrong
    if number != FORMAT:
        age = "an older" if number < FORMAT else "a newer"
        raise ReportError(
            f"{path} was made by {age} version of unlatched, so it can't be compared. Run once "
            "without --compare to make a new one."
        )
    try:
        return OldReport(
            created=str(data["created"]),
            findings=[
                OldFinding(
                    Verdict(finding["verdict"]),
                    str(finding["title"]),
                    Check(finding["check"]),
                    [str(address) for address in finding["paths"]],
                )
                for finding in data["findings"]
            ],
            pages=[
                Page(Check(page["check"]), str(page["path"]), str(page["result"]))
                for page in data["pages"]
            ],
            images=[
                {key: str(image[key]) for key in ("service", "image", "digest")}
                for image in data["images"]
            ],
            not_done=_not_done(data),
        )
    except (KeyError, TypeError, ValueError):
        raise wrong from None


def _not_done(data: dict) -> set[Check]:
    """List the whole-app checks that the earlier run did not finish."""
    not_complete = set(data.get("not_complete") or ())
    if not_complete & {APP_SILENT, APP_REFUSES}:
        # If the app stopped answering or started refusing everything, any check can look closed.
        return set(WHOLE_APP)
    logout = str(data.get("after_logout") or "")
    logins = str(data.get("well_known_logins") or "")
    sign_up = str(data.get("sign_up") or "")
    others = str(data.get("other_accounts") or "")
    headers = str(data.get("login_by_header") or "")
    crashed = bool(data.get("crashed"))
    packed = bool(not_complete & {UNREADABLE, OLD_PACKED})
    tried_user = headers == "not accepted" or (
        headers.startswith("works with")
        and (
            data.get("opened_by") == "the automatic browser"
            or any(finding.get("check") == Check.LOGIN_HEADER for finding in data["findings"])
        )
    )
    asked_by_header = headers.startswith(("works with", "not accepted"))
    done = {
        # If a part of the app crashed or the session ended, pages could stop working for that.
        Check.LOGOUT: logout == "the old session still works"
        or (
            logout.startswith("the old session stopped working")
            and not data.get("session_ended")
            and not crashed
        ),
        Check.LOGIN: _tried_logins(logins),
        Check.SIGN_UP: bool(sign_up) and not sign_up.startswith("not tested"),
        # Checks that look for our test text can miss pages when they are packed twice or crashed.
        Check.SHARING: others.startswith("could ") and not packed and not crashed,
        # Not if it only tried `admin`, because it did not know the name of the account.
        Check.LOGIN_HEADER: tried_user and not packed and not crashed,
        Check.LOCAL_HEADER: asked_by_header and not packed and not crashed,
        # Both of these only use pages where our test text was behind a login.
        Check.OPEN_APP: (asked_by_header or others.startswith("could ")) and not crashed,
    }
    return {check for check, finished in done.items() if not finished}


def _tried_logins(text: str) -> bool:
    if text.startswith("not tested"):
        return False
    if match := re.fullmatch(r"none of the (\d+) we tried works", text):
        return int(match[1]) >= len(COMMON_LOGINS)
    return text.endswith(" works") and text != "every name and password works"


# --- The same address in two runs -------------------------------------------


def place(path: str) -> str:
    """Return the same text for an address in every run, also if a part of it is made up.

    Each run starts with an empty app, so the ids, file names and our own test text are different.
    """
    host, path = split_address(path)

    def same_name(word: re.Match) -> str:
        ours = OUR_TEXT.search(word[0])
        return "0" if ours or is_made_up(word[0]) and not _is_a_name(word[0]) else word[0]

    return host + shape(re.sub(r"[\w-]{8,}", same_name, path))


def _is_a_name(word: str) -> bool:
    """Tell if this is a short name such as `getMyApi`. Its words all have a vowel.

    A code can look like that too, but with 8 letters and digits only about once in 800 times.
    """
    pieces = re.findall(r"[A-Z]?[a-z]+", word)
    return "".join(pieces) == word and all(
        len(piece) > 1 and re.search("[aeiouy]", piece, re.IGNORECASE) for piece in pieces
    )


def is_made_up(word: str) -> bool:
    """Tell a random code from a normal name such as `getUserByName` or `oauth2callback`."""
    if re.search("[a-z]", word) and re.search("[A-Z]", word):
        # A code switches between capitals, small letters and digits all the time.
        if len(re.sub("[_-]", "", word)) < 2.75 * len(_pieces(word)):
            return True
    for part in re.split(r"[_-]", word):
        pieces = _pieces(part)
        numbers = sum(piece.isdigit() for piece in pieces)
        single_letters = any(len(piece) == 1 and piece.isalpha() for piece in pieces)
        if len(part) >= 8 and (numbers > 1 or (numbers and single_letters)):
            return True
    return False


def _pieces(word: str) -> list[str]:
    """Split `getUserByName2` into `get`, `User`, `By`, `Name` and `2`."""
    return re.findall(r"[A-Z]?[a-z]+|[A-Z]+|\d+", word)


# --- Comparing --------------------------------------------------------------


def compare(
    old: OldReport,
    findings: list,
    pages: list[Page],
    closed: set[Check],
    images: list[dict[str, str]],
) -> Comparison:
    """Sort the findings of both reports.

    `closed` has the checks of the whole app that ran and found nothing. Something is only gone if
    we asked for it again and it was closed. The browser doesn't open the same pages every time.
    """
    before = _places(old.findings)
    now = _places(findings)
    asked_before = {(page.check, place(page.path)) for page in old.pages}
    closed_now = {(p.check, place(p.path)) for p in pages if p.result == Verdict.PROTECTED.value}
    closed_now |= {(check, "") for check in closed}

    def known(finding, path):
        # If it was confirmed before and is only a review now, we already knew that it is open.
        verdict = before.get(_key(finding, path))
        return verdict == Verdict.CONFIRMED or verdict == finding.verdict

    def is_gone(finding, path):
        return _key(finding, path) in closed_now

    new = _only(findings, lambda f, path: not known(f, path))
    missing = _only(old.findings, lambda f, path: _key(f, path) not in now)
    updated, added, removed = _image_changes(old.images, images)
    return Comparison(
        since=old.created,
        new=new,
        same=_only(findings, known),
        gone=_only(missing, is_gone),
        not_tested=_only(missing, lambda f, path: not is_gone(f, path)),
        unknown={
            path
            for finding in new
            for path in finding.paths
            if finding.check not in WHOLE_APP and _key(finding, path) not in asked_before
        },
        updated=updated,
        not_done=set(old.not_done),
        added=added,
        removed=removed,
    )


def _key(finding, path: str) -> tuple[Check, str]:
    return finding.check, "" if finding.check in WHOLE_APP else place(path)


def _places(findings: list) -> dict[tuple[Check, str], Verdict]:
    """Return the worst verdict for each address."""
    found: dict[tuple[Check, str], Verdict] = {}
    for finding in findings:
        for path in finding.paths:
            if found.get(_key(finding, path)) != Verdict.CONFIRMED:
                found[_key(finding, path)] = finding.verdict
    return found


def _only(findings: Iterable, wanted) -> list:
    """Keep the addresses for which `wanted` is true, and the findings that still have one."""
    kept = [replace(f, paths=[path for path in f.paths if wanted(f, path)]) for f in findings]
    return [finding for finding in kept if finding.paths]


def _image_changes(
    old: list[dict[str, str]], new: list[dict[str, str]]
) -> tuple[list[str], list[str], list[str]]:
    before = {image["service"]: image for image in old}
    now = {image["service"]: image for image in new}
    updated = sorted(name for name in before.keys() & now.keys() if before[name] != now[name])
    return updated, sorted(now.keys() - before.keys()), sorted(before.keys() - now.keys())
