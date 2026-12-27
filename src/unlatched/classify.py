"""Decide what a response means. Nothing here sends a request."""

import html
import re
from dataclasses import dataclass, replace
from email.utils import parsedate_to_datetime
from enum import Enum
from urllib.parse import quote, unquote

from unlatched.record import split_address

REDIRECTS = (301, 302, 303, 307, 308)
REFUSALS = (401, 403, 404, 410)


class Verdict(Enum):
    CONFIRMED = "confirmed"
    REVIEW = "review"
    PROTECTED = "protected"
    PUBLIC = "public before login"
    SHIPPED = "came with the app"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class Answer:
    """What the app sent back for one request."""

    path: str
    status: int
    headers: list[tuple[str, str]]
    body: bytes
    unreadable: bool = False  # `body` is still packed, so we can't look for our text in it
    cut: bool = False  # `body` is only the start

    def header(self, name: str) -> str:
        return next((v for n, v in self.headers if n.lower() == name.lower()), "")

    @property
    def text(self) -> str:
        """Everything a visitor can read: the page, where it leads and the name of a download."""
        # latin-1 gives every byte a character, so this also works for images.
        body = self.body.decode("latin-1")
        return "\n".join([self.header("Location"), self.header("Content-Disposition"), body])

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


@dataclass(frozen=True)
class Classified:
    verdict: Verdict
    reason: str = ""


def classify(
    control: Answer | None,
    anonymous: Answer | None,
    *,
    canary: str,
    started: float,
    public_before: bool,
    known_pages: list[list[Answer]],
    echoes: list[Answer] | None,
    opened: float | None = None,
) -> Classified:
    """Compare the answer with a login (`control`) and without one. The first match wins.

    `known_pages` holds samples of the login page and of pages that don't exist, each requested
    twice. `echoes` holds answers for the same address with a made-up name instead of the canary.
    It is None if we needed those and did not get them: then the canary in this answer can be just
    the address again, so it proves nothing. `started` is when the run began. `opened` is when
    someone used the app first, or None if we don't know what happens to a picture of a user.
    """
    if control is None or control.status >= 400:
        return Classified(Verdict.SKIPPED, "did not work with your login either")
    if anonymous is None:
        return Classified(Verdict.SKIPPED, "no answer without a login")
    if anonymous.status == 429:
        return Classified(Verdict.SKIPPED, "the app said there were too many requests")
    if contains(anonymous, canary) and echoes is not None:
        if not (echoes and only_repeats(anonymous, echoes, canary, control)):
            return Classified(Verdict.CONFIRMED, f"the answer contains {canary}")
    not_sure = echoes is None and contains(anonymous, canary)
    if says_nothing(anonymous) and not not_sure:
        return Classified(Verdict.SKIPPED, "gave an error without a login")
    refused = anonymous.status in REFUSALS or anonymous.status in REDIRECTS
    if refused and not not_sure:
        return Classified(Verdict.PROTECTED)
    # Some apps show their login page on every address, also before login. So look at this before
    # calling a page public, but don't compare a page with itself.
    others = [samples for samples in known_pages if samples[0].path != anonymous.path]
    if not_sure and anonymous.ok:
        # We never sent our text for these, so with it on them, they can be the file itself: some
        # apps never look at the name in an address.
        others = [s for s in others if not any(contains(sample, canary) for sample in s)]
    if any(same_page(anonymous, samples) for samples in others):
        return Classified(Verdict.PROTECTED)
    if refused:
        return Classified(Verdict.SKIPPED, "could not see if it only repeats the address")
    if public_before:
        return Classified(Verdict.PUBLIC)
    if anonymous.ok and came_with_the_app(anonymous, started):
        return Classified(Verdict.SHIPPED)
    # Some apps copy their own pictures to an empty volume when they start.
    if opened and is_media(anonymous) and is_older(anonymous, opened) and not anonymous.cut:
        if anonymous.ok and anonymous.body == control.body:
            return Classified(Verdict.SHIPPED)
    if not anonymous.ok:
        return Classified(Verdict.REVIEW, f"answers with status {anonymous.status}")
    if anonymous.body == control.body:
        return Classified(Verdict.REVIEW, "gives the same answer as with your login")
    return Classified(Verdict.REVIEW, "gives a different answer than with your login")


def says_nothing(answer: Answer | None) -> bool:
    """Tell if this is no answer about the page: none at all, too many requests or a broken app.

    So the page is not closed. An error can still show private data, so look for our text first.
    """
    return answer is None or answer.status == 429 or answer.status >= 500


def contains(answer: Answer, canary: str) -> bool:
    return canary.lower() in answer.text.lower()


def only_repeats(
    answer: Answer, echoes: list[Answer], canary: str, control: Answer | None = None
) -> bool:
    """Tell if our text is in this answer only because it is in the address.

    `echoes` has the answers for made-up names, and our real text is not in those. `control` is the
    page with a login.
    """
    if same_page(answer, echoes, also_ignore=[canary]):
        return True
    # "Not found" can have the name of a project at the top, but only if that project exists. An app
    # can also give the wrong status to the page itself or to a file, and then it is a leak.
    is_page = control and same_page(replace(answer, status=control.status), [control])
    is_file = answer.header("Content-Disposition")
    return answer.status in REFUSALS and not is_page and not is_file


# --- The same page ----------------------------------------------------------


def same_page(answer: Answer, samples: list[Answer], also_ignore: list[str] | None = None) -> bool:
    """Tell if this is the page in `samples`, apart from what changes on every request.

    The samples are the same page, requested more than once. Whatever differs between them changes
    every time, for example a token or the time. All the rest must be equal.
    """
    if any(sample.status != answer.status for sample in samples):
        return False
    # Error and login pages often repeat the address, so leave out the addresses of all of them.
    addresses = {name for a in [answer, *samples] for name in _address_forms(a.path)}
    ignore = sorted([*addresses, *(also_ignore or [])], key=len, reverse=True)
    words, *sample_words = (_words(a.text, ignore) for a in [answer, *samples])
    if any(len(other) != len(words) for other in sample_words):
        return False
    return all(
        word == options[0] or len(set(options)) > 1
        for word, *options in zip(words, *sample_words, strict=True)
    )


def _address_forms(path: str) -> set[str]:
    """List how a page can write its own address: in full, only the name, and escaped."""
    full, path = path, split_address(path)[1]
    without_query = path.partition("?")[0]
    forms = {full, path, without_query, without_query.rstrip("/").rpartition("/")[2]}
    # Not more, because an address can have thousands of values, and we look for all of them.
    forms |= {part.partition("=")[2] for part in path.partition("?")[2].split("&", 50)[:50]}
    forms |= {unquote(form) for form in forms}
    # An address can have bytes that are not text (see `_raw` in replay.py).
    odd = {"errors": "surrogateescape"}
    forms |= {quote(f, safe="", **odd) for f in forms} | {quote(f, **odd) for f in forms}
    forms |= {html.escape(form) for form in forms}
    # Short ones, such as `/` or `id`, would match all over the page.
    return {form for form in forms if len(form) > 3}


def _words(text: str, ignore: list[str]) -> list[str]:
    if ignore:
        text = re.sub("|".join(map(re.escape, ignore)), "\0", text, flags=re.IGNORECASE)
    # Base64 can end with `=`, which is part of the word and not a separator.
    base64 = r"[\w+/-]{8,}={1,2}(?=[\s\"'<&]|$)|"
    return re.findall(base64 + r"[^\s<>\"'=&;:,(){}\[\]]+|[\s<>\"'=&;:,(){}\[\]]", text)


# --- Files that came with the app -------------------------------------------


def came_with_the_app(answer: Answer, started: float) -> bool:
    """Tell if this file can't hold the user's data, because it is older than the sandbox."""
    kind = answer.header("Content-Type").partition(";")[0].strip().lower()
    if kind in ("text/css", "application/wasm"):
        return True
    if kind.endswith("javascript") or kind.startswith("font/"):
        return True
    return is_older(answer, started)


def is_media(answer: Answer) -> bool:
    kind = answer.header("Content-Type").strip().lower()
    return kind.startswith(("image/", "audio/", "video/"))


def is_older(answer: Answer, moment: float) -> bool:
    """Tell if the app says that this file is from before this moment."""
    try:
        modified = parsedate_to_datetime(answer.header("Last-Modified"))
        # Some apps send 1970 or 1980 for live pages, so such a date proves nothing.
        return modified.year > 1980 and modified.timestamp() < moment - 1
    except (ValueError, TypeError, OverflowError, OSError):
        return False


# --- Folder listings --------------------------------------------------------


def is_listing(answer: Answer) -> bool:
    """Recognise the page a web server makes when a folder has no page of its own."""
    title = r"<(title|h1)>\s*(index of|directory listing|listing directory|directory:)\s"
    # Two patterns, because one for both is slow if a tag has many times `href=` in it.
    parent = r"<a [^<>]*href=\"?\.\./?\""
    by_name = r"<a (?=[^<>]*href=)[^<>]*>\s*parent directory"
    patterns = (title, parent, by_name)
    # Go only writes links, without a title or a link to the parent. So here that is the whole page.
    links = r"<pre>\s*(<a href=\"[^\"<>]*\">[^<>]*</a>\s*)+</pre>"
    go = rf"\s*(<!doctype html>\s*<meta [^<>]*>\s*)?{links}\s*"
    return answer.ok and (
        any(re.search(p, answer.text, re.IGNORECASE) for p in patterns)
        or bool(re.fullmatch(go, answer.text, re.IGNORECASE))
    )


# --- Results ----------------------------------------------------------------


@dataclass(frozen=True)
class Result:
    """What we found out about one address. The address never contains credentials."""

    path: str
    verdict: Verdict
    reason: str
    account: str | None
    redirected: bool = False  # what we found is behind a redirect
    needs: tuple[tuple[str, str], ...] = ()  # headers without which nobody sees it, as we sent them
    picture: bool = False
    without_text: bool = False  # True: we looked, and our test text was not in the answer
    for_everyone: bool = False  # protected, but the page is the same with a login as without one


def is_secret(path: str) -> bool:
    """Tell if an address has a part that nobody can guess: a long random code or a UUID."""
    if re.search(r"[0-9a-f]{20,}|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", path, re.I):
        return True
    # Small letters, capitals and digits together. A long title in an address doesn't have those.
    return any(
        re.search(r"[a-z]", word) and re.search(r"[A-Z]", word) and re.search(r"\d", word)
        for word in re.findall(r"[A-Za-z0-9]{20,}", path)
    )
