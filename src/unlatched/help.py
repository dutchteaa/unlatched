"""A file that people can share when the automatic browser can't get into their app.

It ends up in public places. So everything here chooses what goes in, and no text of the app gets in
without going through `Private`. Nothing here runs Docker or sends anything.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import groupby
from urllib.parse import unquote, urlsplit

from unlatched.compare import is_made_up
from unlatched.compose import one_line

NAME = "unlatched-help.md"
REPORT_HERE = "https://github.com/dutchteaa/unlatched/issues/new?template=bug.yml"
OWN_IMAGE = "an image of your own"
MAX_LINES = 80
FIRST, LAST = 15, 40  # steps that we keep of a long story
MAX_FIELDS = 15  # of one form
MAX_TEXT = 200  # the browser cuts off longer texts of the app

# Everyone can download from these, so the name of an image there is not a private address.
PUBLIC_REGISTRIES = {
    "docker.io",
    "codeberg.org",
    "gcr.io",
    "ghcr.io",
    "lscr.io",
    "mcr.microsoft.com",
    "public.ecr.aws",
    "quay.io",
    "registry.gitlab.com",
}
# These are on every login page, so they don't tell anything about someone's settings. Without them,
# `AUTH=password` would take the word "password" out of every text.
ORDINARY = set(
    """
    0 1 a about account accounts address again agree already an and any are as at back be been
    button by can cannot change characters check choose code confirm continue could create
    current digit digits do does email enter error exist exists false field file files fill
    first for forgot form found from go has have here home if in incorrect info information
    invalid is it last least letter letters log login logout lowercase mail many match me
    message minimum missing must my name need needs new next no not now number numbers of off
    ok old on one only or out page password passwords please register remember repeat required
    reset retry save see send server setup should sign signin signup special start status step
    submit symbol symbols terms than that the there this to token too true try two up
    uppercase use used user username users valid welcome with wrong yes you your
    """.split()
)
URL = re.compile(r"[a-z][a-z0-9+.-]*://[^\s,;\"'<>()]+", re.I)
# While we work on a text, each value in it is one character from this range. It has no letters of
# its own, so we can still see that such a value is a part of an address.
MARK = 0xE000
MARKS = "\ue000-\uf8ff"
PART = rf"[\w{MARKS}-]"
ADDRESS = re.compile(
    rf"[\w{MARKS}.+-]+@[\w{MARKS}.-]+"
    r"|(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?(?:/\S*)?"
    r"|(?:[0-9a-f]*:){2,}[0-9a-f]*"
    rf"|(?:{PART}+\.)+(?:[{MARKS}]|[^\W\d_]{PART}+)(?::\d+)?(?:/\S*)?",
    re.I,
)


class Private:
    """Knows what must not be in the file, and takes it out of every text of the app.

    `values` has pairs of a name and a value, such as the settings of the app. `files` has the text
    of the user's own files that the app can see. `ours` are the addresses of the sandbox.

    An app can write a setting in capitals, shorten it, or use it in an address. So we compare every
    word, and not only the whole value.
    """

    def __init__(
        self, values: Iterable[tuple[str, str]], files: Iterable[str], ours: Iterable[str]
    ):
        self.ours = set(ours)
        self.words: dict[str, str] = {}
        whole: dict[str, str] = {}
        for name, value in values:
            value = one_line(value)
            words = _words(value)
            if len(value) > 3 and value.lower() not in ORDINARY:
                whole.setdefault(value.lower(), name)
            for word in words:
                self.words.setdefault(word, name)
        for text in files:
            for word in _words(text):
                self.words.setdefault(word, "copied file")
        self.names = list(dict.fromkeys(whole.values()))
        self.whole = {value: chr(MARK + self.names.index(name)) for value, name in whole.items()}
        longest_first = sorted(whole, key=len, reverse=True)
        self.values = re.compile("|".join(map(re.escape, longest_first)) or r"(?!)", re.I)

    def clean(self, text: str) -> str:
        """Return a text of the app on one line, without anything private."""
        cut_off = len(text) >= MAX_TEXT
        text = one_line(text[:MAX_TEXT])
        if cut_off:
            # The end can be half a word, and then we would not recognise it.
            text = text.rpartition(" ")[0] + " ..."
        parts, end = [], 0
        for url in URL.finditer(text):
            parts += [self._replace(text[end : url.start()], addresses=True), self.address(url[0])]
            end = url.end()
        return "".join([*parts, self._replace(text[end:], addresses=True)])

    def address(self, address: str) -> str:
        """Return the path, with the names of the parameters but not their values."""
        try:
            url = urlsplit(address)
        except ValueError:
            return "no page"
        if url.scheme not in ("http", "https", "ws", "wss"):
            return "no page"
        host = url.netloc.rpartition("@")[2].lower()
        if host not in self.ours and not re.fullmatch(r"(localhost|127\.0\.0\.1)(:\d+)?", host):
            return "another server"
        shown = "" if host in self.ours else host
        shown += self._path(url.path or "/", url.query)
        if url.fragment.startswith(("/", "!/")):  # the app keeps its pages behind the `#`
            path, _, query = url.fragment.partition("?")
            shown += "#" + self._path(path, query)
        return shown

    def _path(self, path: str, query: str) -> str:
        # What comes after a `;` is often a session.
        parts = [unquote(part.partition(";")[0]) for part in path.split("/")]
        shown = "/".join(map(self._part, parts))
        names = []
        for part in filter(None, query.split("&")):
            name, equals, _ = part.partition("=")
            names.append(self._part(unquote(name)) if equals else "<code>")
        return shown + ("?" + "&".join(names) if names else "")

    def _part(self, part: str) -> str:
        return "<code>" if len(part) > 100 else self._replace(one_line(part))

    def _replace(self, text: str, addresses: bool = False) -> str:
        # Some letters are the same for `re.I`, but not for `lower()`.
        text = self.values.sub(lambda v: self.whole.get(v[0].lower(), "<setting>"), text)
        if addresses:
            text = ADDRESS.sub("<address>", text)
        text = re.sub(r"[\w-]+", lambda chunk: self._chunk(chunk[0]), text)
        text = re.sub(f"[{MARKS}]", lambda mark: f"<{self.names[ord(mark[0]) - MARK]}>", text)
        # A value of two words is one value.
        return re.sub(r"(<[^<>]+>)(?:[\s_-]*\1)+", r"\1", text)

    def _chunk(self, chunk: str) -> str:
        """Clean words with only `-` or `_` between them, such as a part of an address."""
        named = re.sub(r"[^\W_]+", lambda word: self._word(word[0]), chunk)
        rest = re.sub("<[^<>]+>", "", named)
        made_up = len(rest) >= 8 and is_made_up(rest)
        return "<code>" if made_up or re.search(r"[^\W_]{20,}|\d{4,}", rest) else named

    def _word(self, word: str) -> str:
        small = word.lower()
        if small in ORDINARY:
            return word
        # A longer word can have it inside, such as `ZebraWiki`.
        inside = {small[i:j] for i in range(len(small)) for j in range(i + 4, len(small) + 1)}
        found = next((w for w in (small, *sorted(inside)) if w in self.words), None)
        return f"<{self.words[found]}>" if found else word


def _words(text: str) -> list[str]:
    # One letter says nothing, and would be replaced in every text.
    return [word for word in re.findall(r"[^\W_]{2,}", text.lower()) if word not in ORDINARY]


@dataclass(frozen=True)
class Facts:
    """What we know without the browser."""

    versions: str
    images: list[tuple[str, str]]  # how we may call it, and its digest
    changed: list[str]  # only the names of the keys


def image_name(image: str, settings: Iterable[str] = ()) -> str:
    """Return the name if everyone can download it, and without a value from `settings`."""
    name = image.partition("@")[0]
    first, slash, _ = name.partition("/")
    # For Docker, a name with a capital in it is a server too.
    has_registry = slash and re.search(r"[.:A-Z]|^localhost$", first)
    if has_registry and first not in PUBLIC_REGISTRIES:
        return OWN_IMAGE

    def has(text: str, value: str) -> bool:  # as a whole word, so `1` is not in `postgres:16`
        return bool(re.search(rf"(?<![a-z0-9]){re.escape(value)}(?![a-z0-9])", text, re.IGNORECASE))

    without_version = re.sub(r":[^:/]*$", "", name)
    used = [value for value in settings if value and has(name, value)]
    if any(":" in value or has(without_version, value) for value in used):
        return OWN_IMAGE
    return without_version if used else name


def without_details(reason: str) -> str:
    """Keep only our own words. An error can have text of the app or a path of ours in it."""
    ours = r"the automatic browser (stopped(, because it took too long)?|failed)"
    broken = re.match(ours, reason)
    return broken[0] if broken else reason


def help_text(facts: Facts, reason: str, steps: list[dict], private: Private) -> str:
    # An address can have commas and quotes in it. In a sentence of ours, it ends at the next space.
    address = r"\b[a-z]+://\S*[^\s,.]"
    reason = re.sub(address, lambda url: private.address(url[0]), without_details(reason))
    # People can make up keys that start with `x-`. And the images have their own list.
    changed = [key for key in facts.changed if not key.startswith("x-") and key != "image"]
    lines = [
        facts.versions,
        "",
        "Images:",
        *(f"  {name}, {digest}" for name, digest in facts.images[:10]),
        f"Changed or removed in the compose file: {', '.join(changed) or 'nothing'}",
        "",
        f"The browser could not get in: {reason}",
        "",
        "What the browser did:",
        *_shorten([(_line(step, private), _is_about_a_form(step)) for step in steps]),
    ]
    block = "\n".join(lines)
    # Longer than any row of backticks in the text, so the app can't close our block.
    fence = "`" * max([3, *(len(row) + 1 for row in re.findall("`+", block))])
    return (
        "# unlatched could not get into an app\n\n"
        "Read this before you share it (for example at "
        f"{REPORT_HERE}). "
        "We left out passwords, settings and addresses, but only you know what else is private.\n\n"
        f"{fence}text\n{block}\n{fence}\n"
    )


def _is_about_a_form(step: dict) -> bool:
    """Tell if this is a try to get in, a form, or what the app said about one."""
    return any(key in step for key in ("tries", "filled", "says", "fields"))


def _shorten(steps: list[tuple[str, bool]]) -> list[str]:
    """Number the lines. Of a long story, keep those about a form first, but each only once."""
    grouped = [(step, len(list(same))) for step, same in groupby(steps)]
    lines = [line + (f" ({count} times)" if count > 1 else "") for (line, _), count in grouped]
    seen, forms, others = set(), [], []
    for number, ((line, about_a_form), _) in enumerate(grouped):
        (forms if about_a_form and line not in seen else others).append(number)
        seen.add(line)
    # The last one says where the browser gave up.
    order = [*forms[-1:], *forms[:-1], *others[:FIRST], *reversed(others[FIRST:])]
    for size in range(FIRST + LAST, -1, -1):  # until it also fits with the lines about the rest
        result, last = [], -1
        for number in [*sorted(order[:size]), len(lines)]:
            left_out = range(last + 1, number)
            if len(left_out) == 1:  # that takes one line too
                result.append(f"  {number}. {lines[number - 1]}")
            elif left_out:
                result.append(f"  ... {len(left_out)} steps are left out ...")
            if number < len(lines):
                result.append(f"  {number + 1}. {lines[number]}")
            last = number
        if len(result) <= FIRST + LAST + 1:
            break
    return result


def _line(step: dict, private: Private) -> str:
    """Write one step of the browser. See `note()` in browser.py."""
    # These are words of ours.
    if "tries" in step:
        return f"Now tried {step['tries']}"
    if "filled" in step:
        return f"Form: {_fields(step['filled'], private)}"
    at = private.address(step["at"])
    if "fields" in step:
        return f"Stopped at {at}, with these fields: {_fields(step['fields'], private)}"
    if "opened" in step:
        result = step.get("error") or f"status {step.get('status')}"
        line = f"Opened {private.address(step['opened'])} ({result}), and was at {at}"
        if step.get("blocked"):
            line += f". The app wanted to go to {private.address(step['blocked'])}"
        return line
    did = "Could not press" if step.get("failed") else "Pressed"
    line = f'{did} "{private.clean(step["pressed"])}", and was at {at}'
    for address, status in step.get("sent", [])[:3]:
        line += f". It sent the form to {private.address(address)} (status {status})"
    if step.get("silent"):
        line += ". The page sent nothing"
    if says := [private.clean(text) for text in step.get("says", [])]:
        quoted = ", ".join(f'"{text}"' for text in says)
        line += f". The page then said: {quoted}"
    return line


def _fields(fields: list, private: Private) -> str:
    # The kind is a word of the browser itself, such as `email`, and what we did is one of ours.
    shown = [
        f'{kind} "{private.clean(label)}"' + "".join(f" ({did or 'left alone'})" for did in done)
        for kind, label, *done in fields[:MAX_FIELDS]
    ]
    more = [f"and {len(fields) - MAX_FIELDS} more"] if len(fields) > MAX_FIELDS else []
    return ", ".join([*shown, *more]) or "none"
