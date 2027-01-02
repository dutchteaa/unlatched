"""Send recorded requests again: with a login, without one, and with an old one.

Only GET, and only to the sandbox of this run.
"""

import base64
import html
import json
import re
import secrets
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import partial
from itertools import product
from urllib.parse import quote, unquote, unquote_plus, urljoin, urlsplit

import httpx

from unlatched.addon import (
    ANSWER_HEADER,
    HTTPS_HEADER,
    OUR_PATH,
    REPLAY_HEADER,
    request_value,
)
from unlatched.classify import (
    REDIRECTS,
    Answer,
    Classified,
    Result,
    Verdict,
    came_with_the_app,
    classify,
    contains,
    is_listing,
    is_media,
    is_secret,
    only_repeats,
    same_page,
    says_nothing,
)
from unlatched.compose import local_address, local_host
from unlatched.login_headers import Headers, from_this_computer, usable, who_is_asking
from unlatched.record import (
    BEFORE_LOGIN,
    LIVE,
    Exchange,
    NotOurNotes,
    Phase,
    RecordingError,
    split_address,
)
from unlatched.sandbox import SandboxError
from unlatched.well_known import ADDRESSES, KINDS, Kind, what_it_shows

HARMLESS_HEADERS = {
    "accept",
    "accept-language",
    "host",
    "sec-fetch-dest",
    "sec-fetch-mode",
    "sec-fetch-site",
    "user-agent",
    "x-requested-with",
}
NEVER_WITHOUT_LOGIN = {"cookie", "authorization", "proxy-authorization", "referer"}
# These belong to one connection, or ask the app for less than the whole page.
NOT_REPEATED = {
    "accept-encoding",
    "connection",
    "content-length",
    "if-match",
    "if-modified-since",
    "if-none-match",
    "if-range",
    "if-unmodified-since",
    "keep-alive",
    "range",
    "te",
    "transfer-encoding",
    "upgrade",
}
# These are about the request itself or the page that sent it, and never have a login of their own.
FROM_THE_BROWSER = {"cache-control", "content-type", "pragma", "priority", "origin", "referer"}
COPY_THIS = "<copy-from-your-browser>"  # in place of a value that can be a secret
SHORTEST_KEY = 20  # a shorter value can be on a page by chance
CREDENTIAL_PARAMETERS = re.compile(
    r"(access|auth|refresh|id|session|api|x)?[_-]?(token|api[_-]?key|apikey|jwt|sig|signature)"
    r"|auth(orization)?|(j|php)?sess(ion)?[_-]?(id)?|sid|password|passwd|passphrase|pass|pwd|pw|secret",
    re.IGNORECASE,
)
# The names of cookies with a session, such as `connect.sid`. Not `author`, and not `auth_user`,
# because that one has a name in it.
SESSION_COOKIE = re.compile(
    r"^(?!.*(user|name|mail)).*(sess|(?<![a-z])sid(?![a-z])|jwt|auth(?!or(?!i)))", re.IGNORECASE
)
# Such a cookie can also have only a name in it, such as `jane-austen`. A session is random, so it
# is longer than this, and it almost always has a digit or a capital too.
NAME = re.compile(r"[a-z._-]{1,15}")
SIGNATURE = re.compile(r"(x[_-]?)?sig(nature)?", re.IGNORECASE)
# A header with such a name can be a login. A token against forged requests can't.
LOGIN_HEADER = re.compile(
    r"^(?!.*[cx]srf).*(auth|token|sess|(?<![a-z])sid(?![a-z])|key|jwt|secret|pass|credential|login"
    r"|user|account)",
    re.IGNORECASE,
)
# The ones that the automatic browser makes up, also for the second account.
OUR_PASSWORD = re.compile(r"Unlatched-[0-9a-f]{12}-\d")
LOGOUT = re.compile(r"(?<![a-z])(log|sign)[-_]?(out|off)(?![a-z])", re.IGNORECASE)

MAX_FOLDERS = 20  # above one file
Recorded = dict[Phase, list[Exchange]]


TIME_IS_UP = "the time for this test was up"
PROXY_STOPPED = "the proxy of the sandbox stopped"
UNREADABLE = "some pages are packed in a way that we can't open, so we can't see what is in them"
NO_USE = "the private pages gave no answer that we can use"
CHANGED = "the private pages look different now, so we can't tell if they are closed"
NOT_THE_LOGIN = "the private pages also open without the login, if we send the other headers"
LOGIN_ENDED = "the login already stopped working before the logout"
ONLY_A_PART = "gave only a part of a page that is the same for everyone (we can't judge those)"
SAME_ADDRESS = "led to the same address again (we can't tell if it is closed)"
APP_SILENT = "the app stopped answering during the test"
APP_REFUSES = "the app started to refuse everything during the test"
# We ask for pages that are not packed, but some apps don't listen. Of these we only open the first
# two, and never two at once. Other words here, such as `utf-8`, are mistakes, and mean nothing.
PACKERS = {"gzip", "deflate", "x-gzip", "x-deflate", "compress", "x-compress"}
PACKERS |= {"br", "zstd", "dcb", "dcz", "bzip2", "xz", "lzma", "exi", "pack200-gzip"}


class TimeLimit:
    """How long one run may test an app, and why it is not complete if something went wrong.

    An app can keep us busy with pages that are endless, slow or refused, also without meaning to.
    The time that we wait for the user doesn't count.
    """

    def __init__(self, seconds: float = 60 * 60):
        self.end = time.monotonic() + seconds
        self.not_complete: list[str] = []  # why a part was not tested, in our own words
        self.stopped = ""  # the one of those that ended the test
        self.error: Exception | None = None  # after this, we send nothing anymore

    @property
    def left(self) -> float:
        return max(self.end - time.monotonic(), 0)

    def each(self, things: Iterable) -> Iterator:
        """Go through these until the time is up. The rest is then not tested."""
        for thing in things:
            if not self.left:
                self.stop(TIME_IS_UP)
                return
            yield thing

    def missed(self, reason: str) -> None:
        if reason not in self.not_complete:
            self.not_complete.append(reason)

    def stop(self, reason: str) -> None:
        self.missed(reason)
        self.stopped = self.stopped or reason

    @contextmanager
    def keep_results(self):
        """End the test if something breaks here, but keep what we found until then."""
        try:
            yield
        except RecordingError as error:
            self.stop("the app sent or got too many requests to keep them all")
            self.error = error
        except MemoryError as error:
            self.stop("there was not enough memory for the answers of the app")
            self.error = error
        except NotOurNotes as error:
            self.stop("the notes of our own proxy or DNS server were changed")
            self.error = error
        except SandboxError as error:
            if not self.stopped:  # `Replayer` already gave the reason
                self.stop("Docker gave an error")
            self.error = error

    def why(self, reason: str) -> str:
        """Return why a check tested nothing. If the test had to stop, that is the real reason."""
        return self.stopped or reason

    @contextmanager
    def paused(self):
        started = time.monotonic()
        try:
            yield
        finally:
            self.end += time.monotonic() - started


class _NoAnswer(Exception):
    """Our proxy is there, but it got no answer from the app."""


class Replayer:
    """Sends one GET request at a time to the sandbox.

    `secret` is only known to us and our proxy, and has to be in every answer. If the proxy stops,
    another program can get its port, and that one would get our requests and give us its pages.
    """

    def __init__(
        self,
        url: str,
        secret: str,
        *,
        timeout: float = 10,
        live_timeout: float = 4,
        max_size: int = 5 * 1024 * 1024,
        pause: float = 5,
        limit: TimeLimit | None = None,
        proxy_runs: Callable[[], bool] = lambda: True,
    ):
        # Hard rule 1: only test what we started. The sandbox always listens on this address.
        if urlsplit(url).hostname != "127.0.0.1":
            raise ValueError(f"not a sandbox address: {url}")
        self.url = httpx.URL(url)
        self.secret = secret
        self.limit = limit or TimeLimit()
        self.proxy_runs = proxy_runs
        self.timeout = timeout
        self.live_timeout = live_timeout
        self.live: set[str] = set()  # pages that never end, such as live updates
        self.max_size = max_size
        self.pause = pause
        self.client = httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False)

    def get(self, path: str, headers: list[tuple[str, str]]) -> Answer | None:
        """Return the answer, or None if there was none."""
        if self.limit.error:
            raise self.limit.error
        # The app chose this address, for example with a redirect. And our own proxy does what we
        # ask: it could open the sandbox for others, or give our own text as an answer.
        if split_address(path)[1].startswith(OUR_PATH):
            return None
        answer = self._ask(path, headers)
        if answer and answer.status == 429:
            wait = re.fullmatch("[0-9]{1,6}", answer.header("Retry-After"))
            time.sleep(min(int(wait[0]), 30) if wait else self.pause)
            answer = self._ask(path, headers)
        elif answer and answer.status >= 500:
            # An app can have one bad moment, and then this would look like something to review.
            time.sleep(min(1, self.pause))
            answer = self._ask(path, headers)
        return answer

    def _ask(self, path: str, headers: list[tuple[str, str]]) -> Answer | None:
        # The app can close a connection at the moment that the proxy wants to use it again. That is
        # an error from the proxy and says nothing about the app, so ask again.
        for _ in range(3):
            with suppress(_NoAnswer):
                return self._get_once(path, headers)
        return None

    def _get_once(self, path: str, headers: list[tuple[str, str]]) -> Answer | None:
        # Another part of the app is on the same port of this machine. The proxy looks at `Host`.
        host, target = split_address(path)
        if not re.fullmatch(r"((localhost|127\.0\.0\.1)(:\d+)?)?", host) or target[:1] != "/":
            raise ValueError(f"not an address in the sandbox: {path!r}")
        if host:
            headers = [("Host", host), *(h for h in headers if h[0].lower() != "host")]
        # httpx tidies up addresses, such as `/a/../b`. This sends it exactly as the browser did.
        exact = {"target": _raw(target)}
        ours = REPLAY_HEADER, request_value(self.secret)
        body = b""
        page = path.partition("?")[0]
        timeout = self.live_timeout if page in self.live else self.timeout
        deadline = time.monotonic() + timeout
        response, unreadable, cut = None, False, False
        try:
            with self.client.stream(
                "GET",
                self.url,
                headers=[(_raw(n), _raw(v)) for n, v in [*headers, ours]],
                extensions=exact,
                timeout=timeout,
            ) as response:
                self._check(response)
                if "event-stream" in response.headers.get("content-type", ""):
                    self.live.add(page)
                # Packed twice, a few hundred bytes can fill the memory, and nobody asked for that.
                words = response.headers.get("content-encoding", "").lower().split(",")
                packers = [word.strip() for word in words if word.strip() in PACKERS]
                unreadable = packers not in ([], ["gzip"], ["deflate"])
                chunks = response.iter_raw() if unreadable else response.iter_bytes()
                # A page can be endless, such as live updates. The start is enough.
                for chunk in chunks:
                    body += chunk
                    if len(body) > self.max_size or time.monotonic() > deadline:
                        cut = True
                        break
        except (httpx.ConnectError, httpx.ConnectTimeout):
            raise self._stop(PROXY_STOPPED) from None
        except httpx.DecodingError:
            unreadable = True
        except httpx.TransportError:
            cut = True
            if response is None:
                self.check_proxy()
                return None
        finally:
            # httpx remembers cookies, which would turn the next request into a logged-in one.
            self.client.cookies.clear()
        received = [(_text(name).lower(), _text(value)) for name, value in response.headers.raw]
        received = [(name, value) for name, value in received if name != ANSWER_HEADER.lower()]
        return Answer(path, response.status_code, received, body, unreadable, cut)

    def _check(self, response: httpx.Response) -> None:
        """Stop if this is not from our proxy. Don't try again, because someone else gets it."""
        if response.headers.get(ANSWER_HEADER) == self.secret:
            return
        # The proxy makes this error itself, and then it can't add our header.
        made_by_proxy = response.headers.get("server", "").startswith("mitmproxy")
        if response.status_code == 502 and made_by_proxy:
            self.check_proxy()
            raise _NoAnswer
        raise self._stop("another program answered in place of the sandbox")

    def check_proxy(self) -> None:
        """Stop if our proxy is gone. Another program can have its port, and copy its errors."""
        if not self.proxy_runs():
            raise self._stop(PROXY_STOPPED)

    def _stop(self, reason: str) -> SandboxError:
        self.limit.stop(reason)
        return SandboxError(f"{reason[0].upper()}{reason[1:]}, so the test can't go on.")


# An app can send any byte. The proxy writes down addresses and headers in the same way.


def _raw(text: str) -> bytes:
    return text.encode("utf-8", "surrogateescape")


def _text(raw: bytes) -> str:
    return raw.decode("utf-8", "surrogateescape")


# --- The address of the app itself ------------------------------------------


def find_own_address(
    replayer: Replayer,
    settings: str,
    ports: list[int],
    others: Iterable[int] = (),
    asked: Iterable[str] = (),
) -> str | None:
    """Return the address on localhost that this app needs, such as `localhost:3000`, if any.

    Some apps load everything from there, or refuse a form that comes from another address. Most
    apps work on every address, and then the answer is None.

    `others` lists the ports of other parts of the app. If the pages use one of those, they need
    their own address too: the other part often only accepts requests from there, and cookies are
    only shared between ports of the same host. `asked` holds the hosts that the pages asked for.
    """
    ours = replayer.url.netloc.decode()
    status, page, https = _start_page(replayer, ours)
    page += "".join(f"\nhttp://{host} https://{host}" for host in asked)
    own = local_address(page, ports, https) or local_address(settings, ports, https)
    if not own and ports and ours not in settings:
        # We don't know which of these speak HTTPS, so both kinds of addresses count.
        other = local_address(page, [*others], True) or local_address(settings, [*others], True)
        own = local_host(other.partition(":")[0], ports[0], https) if other else None
    if not own:
        return None
    # Ask again as if we already use it. If the app still uses ours, we gave it that one in place
    # of its real address, and the one on localhost is for something else.
    own_status, own_page, _ = _start_page(replayer, own)
    if ours in own_page or own_status >= 400 > status:
        return None
    return own


def find_way_out(replayer: Replayer, settings: str, ports: list[int]) -> str | None:
    """Return an address on localhost that this app can send its visitors to, if any.

    In someone's own browser that is not the sandbox, but maybe their real app. That one can have
    HTTPS in front of it, also if the app itself doesn't speak it.
    """
    page = _start_page(replayer, replayer.url.netloc.decode())[1]
    return local_address(page, ports, True) or local_address(settings, ports, True)


def _start_page(replayer: Replayer, host: str) -> tuple[int, str, bool]:
    """Return the status and the text that a visitor gets who opens the app as `host`.

    Also tell if the app itself speaks HTTPS.
    """
    path, status, text = "/", 599, ""  # an app that doesn't answer refuses this address too
    https = False
    for _ in range(5):
        answer = replayer.get(path, [("Host", host), ("Accept", "text/html")])
        if answer is None:
            break
        status, text = answer.status, text + answer.text
        https = bool(answer.header(HTTPS_HEADER))
        target = _next_path(answer, host, path)
        if target is None:
            break
        path = target
    return status, text, https


def _next_path(answer: Answer, host: str, path: str) -> str | None:
    """Return where this answer sends us, if that is on the same host.

    Only follow a redirect inside the app. Another address can be the user's live app.
    """
    try:
        target = urlsplit(urljoin(f"http://{host}{path}", answer.header("Location")))
    except ValueError:
        return None
    if answer.status not in REDIRECTS or target.netloc != host:
        return None
    return (target.path or "/") + (f"?{target.query}" if target.query else "")


# --- Which requests, and with what ------------------------------------------


def is_logout(path: str) -> bool:
    return bool(LOGOUT.search(unquote(path)))


def without_credentials(path: str, *, secrets: set[str], tokens: Iterable[str] = ()) -> str:
    """Remove the parameters that log someone in, by name or because the value is a known secret.

    A secret can also be a name, such as in `/users/jane-austen`, and without it that would be
    another page. So only what is surely a session, in `tokens`, is removed from everywhere.
    """
    base, question, query = path.partition("?")

    def in_path(parameter: re.Match) -> str:  # such as `;jsessionid=...`
        name, value = map(unquote, parameter.groups())
        return "" if CREDENTIAL_PARAMETERS.fullmatch(name) or value in secrets else parameter[0]

    base = re.sub(r";([^;=/]*)=([^;/]*)", in_path, base)
    for token in tokens:
        if token in unquote(base):
            parts = [(part, unquote(part)) for part in base.split("/")]
            base = "/".join(
                quote(text.replace(token, "your-login"), errors="surrogateescape")
                if token in text
                else part
                for part, text in parts
            )
    names = {part.partition("=")[0] for part in query.split("&")}
    # Many music apps share an API with the login in every address: a name with a password, or
    # with a token and its salt.
    music_api = "/rest/" in base and "u" in names and ("p" in names or {"t", "s"} <= names)
    kept = []
    for parameter in query.split("&"):
        name, _, value = parameter.partition("=")
        if music_api and name in ("u", "p", "t", "s"):
            continue
        # A form writes a space as `+`.
        texts = {unquote(value), unquote_plus(value)}
        if texts & secrets or OUR_PASSWORD.search(value):
            continue
        if any(token in text for token in tokens for text in texts):
            continue
        if not CREDENTIAL_PARAMETERS.fullmatch(unquote(name)):
            kept.append(parameter)
    return base + question + "&".join(kept) if any(kept) else base


def private_passwords(logins: Iterable[tuple[str, str]], addresses: Iterable[str] = ()) -> set[str]:
    """Return the passwords that may not be in the report, or in a request without a login.

    A simple one, such as `admin` or `demo`, is a normal word. An address can have that for another
    reason, and hiding it everywhere would give it away.

    An app can also print an address of its own as a password in its log. We don't guess what looks
    like one, because a random password can start with `/`. It has to be in `addresses`.
    """
    known = [unquote(split_address(address)[1]) for address in addresses]

    def is_address(text: str) -> bool:
        if text.startswith("/"):
            return any(path.startswith(unquote(text)) for path in known)
        return text.lower().startswith(("http://", "https://"))

    return {p for _, p in logins if len(p) >= (12 if p.isalpha() else 6) and not is_address(p)}


def without_login(
    exchange: Exchange, before: list[Exchange], public: set[tuple[str, str]] = frozenset()
) -> list[tuple[str, str]]:
    """Keep only what can't log anyone in: known headers, and what was sent before login too.

    `public` are the headers of `public_headers`.
    """
    known = {(name.lower(), value) for e in before for name, value in e.request_headers} | public
    return [
        (name, value)
        for name, value in exchange.request_headers
        if name.lower() not in NEVER_WITHOUT_LOGIN | NOT_REPEATED
        and (name.lower() in HARMLESS_HEADERS or (name.lower(), value) in known)
    ]


def public_headers(replayer: Replayer, recorded: Recorded) -> set[tuple[str, str]]:
    """Return the headers of an account whose value every visitor can read, such as a public key.

    An app often only sends its key after the login, but a stranger has it too. Without it, we would
    call open data protected.
    """
    # shortcut: the value has to be in a page or a script as it is, and never in `Authorization`.
    not_a_key = NEVER_WITHOUT_LOGIN | NOT_REPEATED | HARMLESS_HEADERS | FROM_THE_BROWSER
    wanted = {
        (name.lower(), value)
        for phase, exchanges in recorded.items()
        if phase.account
        for e in exchanges
        for name, value in e.request_headers
        if name.lower() not in not_a_key and len(value) >= SHORTEST_KEY
    }
    before = before_login(recorded)
    found = set()
    for path, exchange in replayer.limit.each({e.path: e for e in _opened(before)}.items()):
        if not wanted - found:
            break
        if answer := replayer.get(path, without_login(exchange, before)):
            found |= {(n, v) for n, v in wanted if answer.ok and v in answer.text}
    return found


def unknown_headers(exchange: Exchange, sent: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Return the headers that we left out without a login, and that don't look like a login."""
    names = {name.lower() for name, _ in sent} | NEVER_WITHOUT_LOGIN | NOT_REPEATED
    return [
        (name, value)
        for name, value in exchange.request_headers
        if name.lower() not in names and not LOGIN_HEADER.search(name)
    ]


def _is_own_address(value: str, pages: set[str], clean: Callable[[str], str]) -> bool:
    """Tell if this is the address of a page that we recorded, without a credential in it.

    Some apps only give a part of a page if a header says on which page the browser is. Someone who
    can ask for the one address can know the other one too, so it can't log anyone in.
    """
    path = re.sub(r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?(?=/)", "", value)
    return path in pages and clean(path) == path


class Session:
    """The newest cookies and token of one account. Many apps replace them all the time.

    `ours` has our test text and the names of the account. Those are never a secret, and without
    them in an address it would be another page.
    """

    def __init__(self, exchanges: list[Exchange], ours: Iterable[str] = ()):
        self.ours = [text.lower() for text in ours]
        self.cookies: dict[str, str] = {}
        self.authorization: str | None = None
        for exchange in exchanges:
            for name, value in exchange.request_headers:
                if name.lower() == "cookie":
                    self.cookies.update(_cookies(value))
                elif name.lower() == "authorization":
                    self.authorization = value
            self.learn(exchange.response_headers)

    def learn(self, response_headers: list[tuple[str, str]]) -> None:
        for header, value in response_headers:
            if header.lower() == "set-cookie":
                name, _, content = value.partition(";")[0].partition("=")
                if content.strip('" '):
                    self.cookies[name.strip()] = content.strip()

    def headers(self, exchange: Exchange) -> list[tuple[str, str]]:
        """Return the headers of this request with the newest credentials filled in."""
        headers = []
        for name, value in exchange.request_headers:
            if name.lower() in NOT_REPEATED:
                continue
            if name.lower() == "cookie":
                newest = {n: self.cookies.get(n, v) for n, v in _cookies(value).items()}
                value = "; ".join(f"{n}={v}" for n, v in newest.items())
            elif name.lower() == "authorization" and self.authorization:
                value = self.authorization
            headers.append((name, value))
        return headers

    @property
    def secrets(self) -> set[str]:
        token = (self.authorization or "").rpartition(" ")[2]
        # Short values, such as `theme=1`, are not secrets and could be in any address.
        values = {unquote(v) for v in [*self.cookies.values(), token] if len(v) > 7}
        return {v for v in values if not any(v.lower() in text for text in self.ours)}

    @property
    def tokens(self) -> set[str]:
        """Return the secrets that are surely a session, and not a name or a setting."""
        values = {unquote(v) for n, v in self.cookies.items() if SESSION_COOKIE.search(n)}
        values = {value for value in values if not NAME.fullmatch(value)}
        return self.secrets & {*values, unquote((self.authorization or "").rpartition(" ")[2])}


def _cookies(header: str) -> dict[str, str]:
    pairs = (part.strip().partition("=") for part in header.split(";"))
    return {name: value for name, equals, value in pairs if equals}


def with_login(exchange: Exchange, exchanges: list[Exchange]) -> list[tuple[str, str]]:
    return Session(exchanges).headers(exchange)


def as_someone_else(
    page: "Protected", theirs: list[Exchange], session: Session
) -> list[tuple[str, str]]:
    """Return the headers for this page, sent by the account that made the requests in `theirs`.

    `session` has the newest cookies and token of that account.

    Start with nothing that belongs to the first account, and never fall back to it. Otherwise that
    account would open its own page, and we would call it a leak.
    """
    headers = list(page.headers)
    kept = {name.lower() for name, _ in headers}
    newest = {name.lower(): value for e in theirs for name, value in e.request_headers}
    for name, _ in page.exchange.request_headers:
        # This can be an unusual login header, so only use what the other account sent itself.
        if name.lower() not in kept | NEVER_WITHOUT_LOGIN | NOT_REPEATED and name.lower() in newest:
            headers.append((name, newest[name.lower()]))
    if session.cookies:
        headers.append(("Cookie", "; ".join(f"{n}={v}" for n, v in session.cookies.items())))
    if session.authorization:
        headers.append(("Authorization", session.authorization))
    return headers


def headers_for_command(
    credential: str, sent: list[tuple[str, str]], opens: Callable[[set[str]], bool]
) -> tuple[tuple[str, str], ...]:
    """Return the headers that a page needs next to the one with the login, for our command.

    `sent` opened the page. `opens` tells if it also opens with only the headers with these names.
    If that is not clear, return all of them: too many still work, and with too few it looks as if
    we were wrong. Only headers that never have a login keep their value.
    """
    login, always = credential.lower(), {credential.lower(), "host"}
    needed = {name.lower() for name, _ in sent} - always
    if not needed or opens(always):
        return ()
    for name in sorted(needed):
        if opens(always | needed - {name}):
            needed.remove(name)
    return tuple(
        (name, value if name.lower() in HARMLESS_HEADERS else COPY_THIS)
        for name, value in sent
        if name.lower() in needed and name.lower() != login
    )


# --- Check 1: answers without a login ---------------------------------------


@dataclass(frozen=True)
class Protected:
    """A page that works with a login and not without one."""

    path: str  # without credentials
    account: str
    exchange: Exchange
    session: Session
    headers: list[tuple[str, str]]  # the ones that can't log anyone in
    has_canary: bool  # our test text is on it, with a login


@dataclass(frozen=True)
class Private:
    """A page that needs a login, with two samples of what it shows with one."""

    path: str
    exchange: Exchange
    session: Session
    samples: list[Answer]
    headers: list[tuple[str, str]]  # the ones that can't log anyone in


@dataclass
class LoggedOutCheck:
    results: list[Result] = field(default_factory=list)
    canary: str = ""
    protected: list[Protected] = field(default_factory=list)
    private: list[Private] = field(default_factory=list)
    # What we did not get without a login: the address, and the headers that we asked it with.
    refused: list[tuple[str, list[tuple[str, str]]]] = field(default_factory=list)
    # Pages for visitors, such as the login page: two samples, and the headers.
    for_visitors: list[tuple[list[Answer], list[tuple[str, str]]]] = field(default_factory=list)
    login_pages: list[list[Answer]] = field(default_factory=list)  # also if they redirect
    visitor_paths: set[str] = field(default_factory=set)  # all that was opened before the login
    skipped: Counter = field(default_factory=Counter)
    session_ended: bool = False


def check_logged_out(
    replayer: Replayer,
    recorded: Recorded,
    *,
    canary: str,
    started: float,
    opened: float | None = None,
    setup_code: str = "",
    passwords: Iterable[str] = (),
    names: Iterable[str] = (),
) -> LoggedOutCheck:
    """Request every page that was opened while logged in once more, with and without a login.

    A stranger doesn't know the setup code or the passwords, so those count as credentials. But the
    `names` of our account in the app are no secret. `opened` is when someone used the app first.
    """
    before = before_login(recorded)
    public = {e.path for e in _opened(before)}
    for_visitors = {e.path.partition("?")[0] for e in before}
    report = LoggedOutCheck(canary=canary, visitor_paths=for_visitors)
    paths = [e.path for group in recorded.values() for e in _opened(group)]
    addresses = {*paths, *(path.partition("?")[0] for path in paths)}
    if not any(_is_our_picture(e) for phase, es in recorded.items() if phase.account for e in es):
        # If the pictures of the app are open, those of a user can be too, and we did not see that.
        opened = None

    with replayer.limit.keep_results():
        keys = public_headers(replayer, recorded)
        pages = _KnownPages(replayer, before)
        report.for_visitors, report.login_pages = pages.for_visitors, pages.login_pages
        for phase, exchanges in recorded.items():
            if phase.account is None:
                continue
            session = Session(exchanges, [canary, *names])
            leads_to = {_page(e.path): _leads_to(e) for e in exchanges}
            starts = _where_redirects_started(replayer, exchanges, canary)
            private = []
            for exchange in replayer.limit.each(_unique_pages(exchanges, report.skipped)):
                control = replayer.get(exchange.path, session.headers(exchange))
                if control:
                    session.learn(control.headers)
                known_secrets = session.secrets | {*passwords, setup_code} - {""}
                clean = partial(without_credentials, secrets=known_secrets, tokens=session.tokens)
                path = clean(exchange.path)
                headers = without_login(exchange, before, keys)
                anonymous = known = None
                echoes, behind, unknown, needed = [], None, [], []
                if control and control.status < 400:
                    unknown = unknown_headers(exchange, headers)
                    place = [(n, v) for n, v in unknown if _is_own_address(v, addresses, clean)]
                    asked = replayer, path, headers, place, control, canary
                    anonymous, headers, needed = _as_visitor(*asked)
                    known = pages.like(path, headers)
                    if anonymous and anonymous.status >= 500 and not contains(anonymous, canary):
                        # Maybe the app just broke, and then this page breaks with a login too.
                        control = replayer.get(exchange.path, session.headers(exchange))
                        if control:
                            session.learn(control.headers)
                    # An app that asks for a login sends a visitor to another place.
                    if (
                        control
                        and anonymous
                        and anonymous.status in REDIRECTS
                        and _leads_to(control) == _leads_to(anonymous)
                    ):
                        leave = for_visitors, known_secrets, leads_to
                        asked = replayer, path, headers, anonymous, canary
                        anonymous, behind = _look_behind(*asked, pages.login_pages, leave)
                    if anonymous and contains(anonymous, canary):
                        asked = replayer, path, headers, anonymous, canary
                        if _only_asks_for_login(*asked, None if behind is False else for_visitors):
                            echoes = [anonymous, anonymous]
                        elif canary in unquote(path):
                            if not behind:  # behind a redirect, we just did this
                                echoes = _echoes(*asked, pages.login_pages)
                        elif start := starts.get(exchange.path):
                            # This address can have our text in code, and then the page can read it.
                            # Go past the pages for visitors too, because this can be one of them.
                            start = without_credentials(
                                start, secrets=known_secrets, tokens=session.tokens
                            )
                            leave = set(), known_secrets, {}
                            asked = replayer, start, headers, anonymous, canary
                            echoes = _echoes(*asked, pages.login_pages, leave)
                            # If that one says nothing, all we know is that this page is open.
                            echoes = echoes or []
                result = classify(
                    control,
                    anonymous,
                    canary=canary,
                    started=started,
                    public_before=exchange.path in public,
                    known_pages=known or [],
                    echoes=echoes,
                    opened=opened,
                )
                if (
                    result.verdict == Verdict.REVIEW
                    and anonymous.ok
                    and anonymous.body != control.body
                    and not contains(anonymous, canary)
                    and pages.show_this_now(anonymous, known, headers)
                ):
                    result = Classified(Verdict.PROTECTED)
                with_key = any((name.lower(), value) in keys for name, value in headers)
                if result.verdict == Verdict.REVIEW and with_key and _gave_no_rows(anonymous):
                    result = Classified(Verdict.PROTECTED)
                sent = []
                if result.verdict == Verdict.CONFIRMED:
                    sent = _needed_for_command(replayer, path, headers, anonymous, needed)
                if sent:
                    names = " and ".join(name for name, _ in sent)
                    reason = f"{result.reason}, with the header {names} that every visitor gets"
                    result = replace(result, reason=reason)
                if needed and result.verdict == Verdict.REVIEW:
                    result = Classified(Verdict.SKIPPED, ONLY_A_PART)
                elif needed and result.verdict == Verdict.CONFIRMED:
                    extra = " and ".join(f"{n}: {quote(v, safe=':/?=&%')}" for n, v in needed)
                    result = replace(result, reason=f"{result.reason}, with the header {extra}")
                elif (
                    unknown
                    and result.verdict == Verdict.PROTECTED
                    and _is_same_place(replayer, anonymous, headers)
                ):
                    # If the login is not enough either, the login is not the difference.
                    names = {name for name, _ in unknown}
                    fewer = [(n, v) for n, v in session.headers(exchange) if n not in names]
                    if not (again := replayer.get(exchange.path, fewer)) or not again.ok:
                        result = Classified(Verdict.SKIPPED, SAME_ADDRESS)
                reason = ("after a redirect, " if behind else "") + result.reason
                needs = (*sent, *needed) if result.verdict == Verdict.CONFIRMED else ()
                found = Result(path, result.verdict, reason, phase.account, bool(behind), needs)
                if anonymous:
                    read = not (anonymous.unreadable or anonymous.cut)
                    without_text = read and not contains(anonymous, canary)
                    picture = _is_picture(anonymous)
                    found = replace(found, picture=picture, without_text=without_text)
                if result.verdict == Verdict.PROTECTED and anonymous.ok and control.ok:
                    # Such as the frame of an app, that gets everything on it from a script.
                    same = any(same_page(control, samples) for samples in known or [])
                    found = replace(found, for_everyone=same)
                report.results.append(found)
                if result.verdict == Verdict.PUBLIC and anonymous.unreadable:
                    # Since then, our text can be on it. That can't be in a file of the app itself.
                    if not came_with_the_app(anonymous, started):
                        replayer.limit.missed(UNREADABLE)
                if result.verdict == Verdict.PROTECTED:
                    report.refused.append((path, headers))
                if result.verdict == Verdict.PROTECTED and control.ok:
                    if control.unreadable:
                        replayer.limit.missed(UNREADABLE)
                    has_canary = contains(control, canary)
                    report.protected.append(
                        Protected(path, phase.account, exchange, session, headers, has_canary)
                    )
                    if len(private) < 10:
                        private.append((path, exchange, control, anonymous, headers))
            # Ask for these once more. The logout check needs to know which parts always change, and
            # if they don't work anymore, the session ended while we were testing.
            for path, exchange, control, anonymous, headers in replayer.limit.each(private):
                again = replayer.get(exchange.path, session.headers(exchange))
                if says_nothing(again):
                    continue
                if again.status != control.status:
                    report.session_ended = True
                    continue
                session.learn(again.headers)
                if not same_page(anonymous, [control, again]):
                    samples = [control, again]
                    report.private.append(Private(path, exchange, session, samples, headers))
    return report


def _gave_no_rows(answer: Answer) -> bool:
    """Tell if this is how a database says no to someone who has its public key.

    One that the page talks to itself gives an empty list, or a 406 if the page asked for one row.
    """
    return answer.status == 406 or (answer.ok and answer.body.strip() == b"[]")


def _needed_for_command(
    replayer: Replayer, path: str, headers: list, answer: Answer, place: list
) -> list[tuple[str, str]]:
    """Return what our command has to send too, such as a public key. `place` is added anyway."""
    extra = [
        h
        for h in headers
        if h[0].lower() not in HARMLESS_HEADERS and not h[0].lower().startswith("sec-")
        if h not in place
    ]
    # Leave out one at a time, because a browser also sends headers that no page needs.
    needed = list(extra)
    for header in extra:
        fewer = [h for h in headers if h != header and (h not in extra or h in needed)]
        bare = replayer.get(path, fewer)
        if bare and bare.status == answer.status and same_page(bare, [answer]):
            needed.remove(header)
    return needed


def _as_visitor(
    replayer: Replayer, path: str, headers: list, place: list, control: Answer, canary: str
) -> tuple[Answer | None, list, list]:
    """Ask for a page without a login, and with the headers in `place` if it is not open.

    Those say on which page the browser was, and some apps only give a part of a page with them. So
    a closed page can also be one where we left those out. Return the answer, the headers for the
    next requests, and the headers that this answer needed.
    """
    answer = replayer.get(path, headers)
    is_open = answer and (contains(answer, canary) or same_page(answer, [control]))
    if not place or says_nothing(answer) or is_open:
        return answer, headers, []
    headers = [*headers, *place]
    there = replayer.get(path, headers)
    if there and (
        contains(there, canary)
        or same_page(there, [control])
        or _is_same_place(replayer, answer, headers)
    ):
        return there, headers, place
    return answer, headers, []


def look_again(replayer: Replayer, first: LoggedOutCheck) -> None:
    """Take new samples of the private pages, because a second account can change them.

    The logout check compares with these. With old samples, a page such as "2 members" would look
    like a session that ended.

    This is also the last time that we ask something with a login that has to work. So here we
    notice an app that lost its database, but can still refuse strangers.
    """
    limit, answered = replayer.limit, False
    with limit.keep_results():
        for page in limit.each([*first.private]):
            samples = []
            for _ in range(2):
                headers = page.session.headers(page.exchange)
                sample = replayer.get(page.exchange.path, headers)
                answered = answered or not says_nothing(sample)
                if says_nothing(sample):
                    break
                if sample.status != page.samples[0].status:
                    first.session_ended = True
                    first.private.remove(page)  # the logout can't close it anymore
                    break
                page.session.learn(sample.headers)
                samples.append(sample)
            else:
                page.samples[:] = samples
        if first.private and not answered and not limit.stopped:
            # One lost answer proves nothing, so ask once more.
            page = first.private[0]
            sample = replayer.get(page.exchange.path, page.session.headers(page.exchange))
            if says_nothing(sample):
                limit.missed(APP_SILENT)
            else:
                page.session.learn(sample.headers)


def check_still_there(replayer: Replayer, first: LoggedOutCheck) -> None:
    """Look if the app still refuses what it refused before. If not, the test is not complete.

    An app can also stop without an error, or answer "too many requests" to everything. Then all
    pages look closed, or were not tested, and nothing else would say so.
    """
    with replayer.limit.keep_results():
        # More than one request, because one lost answer proves nothing.
        requests = (first.refused * 2)[:3]
        if requests and all(says_nothing(replayer.get(*request)) for request in requests):
            replayer.limit.missed(APP_SILENT)


def check_not_banned(replayer: Replayer, first: LoggedOutCheck) -> None:
    """Look if visitors can still open the pages that are for them.

    Some apps refuse everything from an address that asks for too much, or that tries too many
    passwords. Then all other pages look closed too. One page can also close for another reason,
    such as the one to sign up, so this only counts if it happened to all of them.
    """
    with replayer.limit.keep_results():
        pages = (first.for_visitors * 2)[:5]
        now = [(samples, replayer.get(samples[0].path, headers)) for samples, headers in pages]
        now = [(samples, answer) for samples, answer in now if not says_nothing(answer)]
        refused = all(not a.ok and _leads_to(a) != _leads_to(samples[0]) for samples, a in now)
        if now and (refused or _became_one_page(now)):
            replayer.limit.missed(APP_REFUSES)


def _leads_to(answer: Answer | Exchange) -> tuple[int, str]:
    headers = answer.headers if isinstance(answer, Answer) else answer.response_headers
    location = next((value for name, value in headers if name.lower() == "location"), "")
    return answer.status, _page(location)


def _is_same_place(replayer: Replayer, answer: Answer, headers: list[tuple[str, str]]) -> bool:
    """Tell if this only leads to the page that we asked for, with something else after the `?`."""
    address = _next_address(replayer, answer, headers)
    return bool(address) and _page(address) == _page(answer.path)


def _page(address: str) -> str:
    # What comes after the `?` can be new for every visit.
    return address.partition("?")[0]


def _became_one_page(now: list[tuple[list[Answer], Answer]]) -> bool:
    """Tell if different pages now all give the same new one, such as "you are blocked" with a 200.

    With only one page for visitors, we can't see this: a page can also just change.
    """
    pages, answers = zip(*now, strict=True)
    if all(same_page(samples[0], pages[0]) for samples in pages):
        return False
    # The first page is in here more than once, so we see what changes on every request.
    again = [answer for answer in answers if answer.path == answers[0].path]
    return all(same_page(answer, again) for answer in answers) and not any(
        same_page(answers[0], samples) for samples in pages
    )


def browser_of(exchange: Exchange) -> str:
    return next((v for n, v in exchange.request_headers if n.lower() == "user-agent"), "")


def by_a_visitor(
    replayer: Replayer, seen: list[Exchange], before: list[Exchange], logged_in: list[Exchange]
) -> list[Exchange] | None:
    """Return the requests in `seen` that someone made as a visitor, in a second browser.

    What a visitor opens is public, so a mistake here would hide a leak. Someone can use a browser
    that is logged in too. Then return None, and use nothing of it. `before` and `logged_in` are
    from the first browser, and its requests in `seen` never count. All private windows of one
    browser share their cookies, so we have to see the name of another one.
    """
    first = {browser_of(e) for e in [*before, *logged_in]}
    theirs = [e for e in seen if browser_of(e) and browser_of(e) not in first]
    if not theirs:
        return []
    if theirs[0].sent_cookies:
        return None  # used before, and we may not know the session in it
    ours = [*logged_in, *(e for e in seen if browser_of(e) in first)]
    session = _words(ours) - _words(before, skip={"cookie"})  # it can keep the same cookie
    if any(word in text for e in theirs for text in _texts(e) for word in session):
        return None
    if any(without_credentials(e.path, secrets=set()) != e.path for e in theirs):
        return None
    # Someone can log in after all, with a request that writes or over a live connection.
    sends = (e.method not in ("GET", "HEAD", "OPTIONS") or e.why_skipped == LIVE for e in theirs)
    theirs = theirs[: next((i for i, sent in enumerate(sends) if sent), len(theirs))]
    known = {e.path for e in before}
    pages = {e.path: e for e in _opened(theirs) if e.path not in known}
    if any(map(is_logout, pages)):
        return None
    for path, exchange in pages.items():
        answer = None if replayer.limit.stopped else replayer.get(path, without_login(exchange, []))
        if not (answer and answer.ok):
            return None  # it needs something of that browser, and that can be a login
    return theirs or None


def _words(exchanges: list[Exchange], skip: Iterable[str] = ()) -> set[str]:
    """Return everything long enough to be a session, in the headers that can have one."""
    texts = []
    for e in exchanges:
        texts += [(name.lower(), value) for name, value in e.request_headers]
        cookies = [value for name, value in e.response_headers if name.lower() == "set-cookie"]
        texts += [("cookie", value.partition(";")[0]) for value in cookies]
    skip = {*skip, *HARMLESS_HEADERS, *NOT_REPEATED, *FROM_THE_BROWSER}
    words = set()
    for name, value in texts:
        if name not in skip and not name.startswith("sec-"):
            # Not the name before a `=`: that is the same in every browser.
            values = re.sub(r"[^\s\"',;=]+=(?=[^\s,;=])", " ", f"{value} {unquote(value)}")
            words |= {word for word in re.split(r"[\s\"',;=]+", values) if len(word) > 7}
    return words


def _texts(exchange: Exchange) -> list[str]:
    texts = [exchange.path, *(value for _, value in exchange.request_headers)]
    return [*texts, *map(unquote, texts)]


def before_login(recorded: Recorded) -> list[Exchange]:
    return [e for phase, group in recorded.items() if phase.name == BEFORE_LOGIN for e in group]


def _unique_pages(exchanges: list[Exchange], skipped: Counter) -> list[Exchange]:
    """Return the newest request for each page, and count the ones we never send again."""
    pages = {}
    for exchange in exchanges:
        if exchange.why_skipped:
            skipped[exchange.why_skipped] += 1
        elif exchange.method != "GET":
            skipped["asked for headers only (HEAD)"] += 1
        elif is_logout(exchange.path):
            skipped["would end your session"] += 1
        else:
            pages[exchange.path] = exchange
    return list(pages.values())


def _echoes(
    replayer: Replayer,
    path: str,
    headers: list,
    answer: Answer,
    canary: str,
    for_visitors: list[list[Answer]],
    leave: tuple | None = None,
) -> list[Answer] | None:
    """Request the same address with made-up names, to see if the app just repeats the name.

    `answer` is what the app says to the real one. If that is the page behind a redirect, `leave`
    says where `_follow` stops, and we go to the page behind these too. Return None if we can't
    compare it, and nothing if our real text is there for a made-up name: nobody repeated that.

    `for_visitors` has the pages that everyone gets. Our text can be the name of the whole site, and
    then it is on every page.
    """

    def ask(address: str) -> Answer | None:
        found = replayer.get(address, headers)
        return _follow(replayer, found, headers, *leave) if leave else found

    def made_up() -> Answer | None:
        name = f"unlatched-{secrets.token_hex(4)}"
        return ask(re.sub(re.escape(canary), name, path))

    echoes = [made_up(), made_up()]
    if any(echo is None or echo.status == 429 or echo.unreadable for echo in echoes):
        return None
    if echoes[0].status != echoes[1].status:
        return None
    if echoes[0].status >= 500 and echoes[0].status != answer.status:
        # Some apps always break on a name that they don't have. That is a real difference, but only
        # if the page itself works in between. Otherwise the app was broken for a moment.
        again = ask(path)
        works = again and again.status == answer.status and contains(again, canary)
        last = made_up() if works else None
        if last is None or last.status < 500:
            return None
    if not any(contains(echo, canary) for echo in echoes):
        return echoes
    # Every name leads to the same file or list. Or our text is just on every page.
    part = split_address(path)[0]
    made_up = [f"/{secrets.token_hex(8)}/{secrets.token_hex(8)}" for _ in range(2)]
    missing = [replayer.get((f"http://{part}" if part else "") + p, headers) for p in made_up]
    if any(page is None or page.status == 429 for page in missing):
        return None
    # One page with our text can be a leak too, such as a start page with a list of new notes.
    shown = [samples for samples in for_visitors if samples[0].ok]
    on_all = bool(shown) and all(contains(samples[0], canary) for samples in shown)
    if not on_all and not contains(missing[0], canary):
        return []
    return echoes if any(same_page(answer, s, [canary]) for s in [*shown, missing]) else None


def _only_asks_for_login(
    replayer: Replayer,
    path: str,
    headers: list[tuple[str, str]],
    answer: Answer | None,
    canary: str,
    for_visitors: set[str] | None,
) -> bool:
    """Tell if this is a redirect to a page for visitors, that only repeats the address of `path`.

    Such as `/login?next=/notes/...`. A made-up name can't show that, if the app first looks if the
    note exists. Many apps write the address on the page too. But an app can also send the private
    page along, and then our text is left if we take these addresses out.

    `for_visitors` is None if we already looked at that page, and our text is not on it.
    """
    if answer is None or canary not in unquote(path):
        return False
    place = split_address(_next_address(replayer, answer, headers) or "")[1]
    if for_visitors is not None and place.partition("?")[0] not in for_visitors:
        return False
    forms = set()
    for address in (answer.header("Location"), split_address(path)[1]):
        forms |= {address, html.escape(address), quote(address, safe="")}
    text = answer.text
    for form in sorted(forms, key=len, reverse=True):
        text = text.replace(form, "")
    return canary not in text.lower()


def _next_address(replayer: Replayer, answer: Answer, headers: list[tuple[str, str]]) -> str | None:
    """Return where this answer sends us, written like in the recording, if we may go there."""
    part, path = split_address(answer.path)
    sent = {name.lower(): value for name, value in headers}
    host = part or sent.get("host") or replayer.url.netloc.decode()
    path = _next_path(answer, host, path)
    return path and (f"http://{part}" if part else "") + path


def _where_redirects_started(
    replayer: Replayer, exchanges: list[Exchange], canary: str
) -> dict[str, str]:
    """Map each address that a redirect led to, to the first one before it with our text in it."""
    starts = {}
    for e in exchanges:
        start = starts.get(e.path) or (e.path if canary in unquote(e.path) else None)
        if start is None or e.method != "GET" or is_logout(e.path):
            continue
        answer = Answer(e.path, e.status or 0, e.response_headers, b"")
        if address := _next_address(replayer, answer, e.request_headers):
            starts.setdefault(address, start)
    return starts


def _follow(
    replayer: Replayer,
    answer: Answer | None,
    headers: list[tuple[str, str]],
    for_visitors: set[str],
    known_secrets: set[str],
    leads_to: dict[str, tuple[int, str]],
) -> Answer | None:
    """Return the page that a visitor ends up on after a redirect, or the last redirect that we saw.

    Many apps keep files in another place, and send you there with a link that works for everyone.
    Stay inside this part of the app. A page that was opened before the login, such as the login
    page, is for visitors, so we don't have to look there.

    `leads_to` has what the browser got with a login. If a visitor is sent to another place halfway,
    the app asks for a login there. The answer is None if we got none.
    """
    for _ in range(5):
        if answer is None or answer.status not in REDIRECTS:
            return answer
        address = _next_address(replayer, answer, headers)
        path = split_address(address)[1] if address else ""
        if not path or is_logout(path) or path.partition("?")[0] in for_visitors:
            return answer
        if any(secret in unquote(path) for secret in known_secrets):
            return answer
        answer = replayer.get(address, headers)
        if answer and answer.status in REDIRECTS:
            if leads_to.get(_page(answer.path), _leads_to(answer)) != _leads_to(answer):
                return answer
    return answer


def _look_behind(
    replayer: Replayer,
    path: str,
    headers: list,
    answer: Answer,
    canary: str,
    for_visitors: list[list[Answer]],
    leave: tuple,
) -> tuple[Answer | None, bool | None]:
    """Follow this redirect of `path`. Return the answer that counts, and if our text is behind it.

    The answer is None if we can't tell what is there. The second one is None if we saw no page.
    """
    end = _follow(replayer, answer, headers, *leave)
    if says_nothing(end):
        return None, None
    if not end.ok:
        return answer, None
    # A page can repeat its own address, or the one where we started, also if its own address only
    # has that one in code.
    shown = _shows_canary(replayer, end.path, headers, end, canary, for_visitors, leave)
    if shown and canary in unquote(path):
        shown = _shows_canary(replayer, path, headers, end, canary, for_visitors, leave)
    return {True: end, False: answer, None: None}[shown], shown


def _shows_canary(
    replayer: Replayer,
    path: str,
    headers: list,
    answer: Answer | None,
    canary: str,
    for_visitors: list[list[Answer]],
    leave: tuple | None = None,
    control: Answer | None = None,
) -> bool | None:
    """Tell if our text is in this answer, and not only because it repeats the address.

    With `leave`, this is the page behind a redirect of `path`, see `_echoes`. `control` is the same
    page as its owner sees it. Return None if this answer says nothing. That is not the same as a
    page that is closed.
    """
    if answer is None or answer.status == 429:
        return None
    if contains(answer, canary):
        if canary not in unquote(path):
            return True
        echoes = _echoes(replayer, path, headers, answer, canary, for_visitors, leave)
        if echoes is None:
            return None
        if not (echoes and only_repeats(answer, echoes, canary, control)):
            return True
    if answer.unreadable:
        replayer.limit.missed(UNREADABLE)
    return None if says_nothing(answer) or answer.unreadable else False


class _KnownPages:
    """Samples of what the app shows to people without access. Each page is requested twice."""

    def __init__(self, replayer: Replayer, before: list[Exchange]):
        self.replayer = replayer
        self.cache: dict[tuple[str, str], list[Answer]] = {}
        self.login_pages: list[list[Answer]] = []
        self.for_visitors, moved = [], []  # see `LoggedOutCheck`
        for path, exchange in {e.path: e for e in before}.items():
            kind = dict((n.lower(), v) for n, v in exchange.response_headers).get(
                "content-type", ""
            )
            is_page = exchange.method == "GET" and exchange.status == 200 and "html" in kind
            if is_page and len(self.login_pages) < 5:
                headers = without_login(exchange, [])
                samples = self._add(self.login_pages, [path, path], headers)
                if all(sample and sample.ok for sample in samples):
                    self.for_visitors.append((samples, headers))
                elif all(sample and sample.status in REDIRECTS for sample in samples):
                    moved.append((samples, headers))
                # Some login pages have the address you came from in them, in code. Asking for two
                # made-up addresses shows which part that is, so we can ignore exactly that part.
                more = path + ("&" if "?" in path else "?")
                made_up = [f"{more}unlatched={secrets.token_hex(n)}" for n in (4, 9)]
                self._add(self.login_pages, made_up, headers)
        # If the start page was the form for the first account, it can lead to the login now. Only
        # use it if nothing else is open, because it can also be a page that closed.
        self.for_visitors = self.for_visitors or moved

    def like(self, path: str, headers: list) -> list[list[Answer]]:
        """Return the login pages, and the page for a path that can't exist next to this one."""
        folder, _, name = path.partition("?")[0].rpartition("/")
        suffix = "." + name.rpartition(".")[2] if "." in name else ""
        key = (folder, suffix)
        if key not in self.cache:
            self.cache[key] = []
            made_up = [f"{folder}/{secrets.token_hex(8)}{suffix}" for _ in range(2)]
            self._add(self.cache[key], made_up, headers)
        return [*self.login_pages, *self.cache[key]]

    def show_this_now(self, answer: Answer, known: list[list[Answer]], headers: list) -> bool:
        """Tell if this is one of the `known` pages after all, with another time on it.

        Our two samples can be from the same second, and then we don't know which part is the time.
        So ask for that page once more. That sample stays, so this happens only a few times.
        """
        for samples in known:
            if samples[0].path == answer.path:
                continue
            # With the answer itself as a sample, every word may differ. So this only looks if the
            # pages have the same number of words. If not, we don't have to ask.
            if same_page(answer, [*samples, answer]):
                now = self.replayer.get(samples[0].path, headers)
                if now and same_page(answer, [*samples, now]):
                    samples.append(now)
                    return True
        return False

    def _add(self, pages: list, paths: list[str], headers: list) -> list[Answer | None]:
        """Request these, and keep the answers if we got all of them."""
        answers = [self.replayer.get(path, headers) for path in paths]
        if None not in answers:
            pages.append(answers)
        return answers


# --- Check 2: open folder listings ------------------------------------------


@dataclass
class ListingCheck:
    results: list[Result] = field(default_factory=list)  # only the folders that show a list
    files: list[Result] = field(default_factory=list)  # the ones that send our file itself
    closed: list[str] = field(default_factory=list)


def check_listings(
    replayer: Replayer, recorded: Recorded, *, canary: str, names: Iterable[str] = ()
) -> ListingCheck:
    """Request the folders above every recorded file, without a login."""
    before = before_login(recorded)
    check = ListingCheck()
    with replayer.limit.keep_results():
        for phase, exchanges in recorded.items():
            if phase.account is None:
                continue
            files = [
                e
                for e in exchanges
                if e.method == "GET" and "." in e.path.partition("?")[0].rpartition("/")[2]
            ]
            # The app may have given our file another name. It is still ours if it has the canary.
            shown, uploads = [canary], []
            for file in files:
                name = unquote(file.path.partition("?")[0].rpartition("/")[2])
                if file.canary_received:
                    shown.append(name)
                if canary in name:
                    uploads.append(name)
            opened = {e.path.partition("?")[0] for e in exchanges}
            session = Session(exchanges, [canary, *names])
            folders = {
                folder: file
                for file in files
                for folder in _folders_above(
                    without_credentials(file.path, secrets=session.secrets, tokens=session.tokens)
                )
            }
            in_order = sorted(folders.items(), key=lambda item: item[0])
            for folder, file in replayer.limit.each(in_order):
                answer = replayer.get(folder, without_login(file, before))
                if says_nothing(answer):
                    continue
                if answer.unreadable and answer.ok:  # an error is closed, also if it is packed
                    replayer.limit.missed(UNREADABLE)
                    continue
                # There are more kinds of lists than we know. The name of our file is proof enough,
                # but leave a page that the browser opened itself to check 1.
                skip = folder in opened or canary in unquote(folder)
                has_upload = answer.ok and any(contains(answer, name) for name in uploads)
                listed = is_listing(answer)
                if not listed and (skip or not has_upload):
                    check.closed.append(folder)
                    continue
                page = replace(answer, headers=[])  # the name of a download is not on the page
                on_page = any(contains(page, name) for name in uploads)
                if not listed and (_is_one_file(answer) or not on_page):
                    # Our file opens without its name. Its full address can still be closed.
                    reason = f"the answer contains {canary}"
                    file = Result(folder, Verdict.CONFIRMED, reason, phase.account)
                    check.files.append(replace(file, picture=_is_picture(answer)))
                    continue
                ours = next((name for name in shown if contains(page, name)), None)
                verdict = Verdict.CONFIRMED if ours else Verdict.REVIEW
                # Without spaces and new lines, a name can't look like a sentence of ours.
                reason = "shows a list of files"
                if ours:
                    reason = f"the list of files contains {quote(ours)}"
                check.results.append(Result(folder, verdict, reason, phase.account))
    return check


def _is_our_picture(exchange: Exchange) -> bool:
    """Tell if the app gave back a picture that we uploaded. A drawing can only have our name."""
    headers = {name.lower(): value.strip().lower() for name, value in exchange.response_headers}
    kind = headers.get("content-type", "")
    is_picture = kind.startswith("image/") and "svg" not in kind
    return is_picture and exchange.canary_received and exchange.method == "GET"


def _is_picture(answer: Answer) -> bool:
    return answer.header("Content-Type").strip().lower().startswith("image/")


def _is_one_file(answer: Answer) -> bool:
    is_download = answer.header("Content-Disposition").strip().lower().startswith("attachment")
    return is_download or is_media(answer)


def _folders_above(path: str) -> list[str]:
    host, path = split_address(path)
    start = f"http://{host}/" if host else "/"
    # An app can make an address with thousands of folders. All of those don't fit in the memory.
    parts = path.partition("?")[0].split("/", MAX_FOLDERS + 1)[1:-1]
    return [start + "/".join(parts[: i + 1]) + "/" for i in range(len(parts)) if all(parts)]


# --- Check 3: the session after logout --------------------------------------


@dataclass
class LogoutCheck:
    tested: int = 0
    unanswered: int = 0  # private pages that we know nothing about
    still_open: list[str] = field(default_factory=list)
    not_tested: str | None = None  # why
    token_expires: float | None = None
    credential: str = "Cookie"  # the header that keeps the user logged in
    needs: tuple[tuple[str, str], ...] = ()  # the other headers, for the first one in `still_open`
    more_cookies: bool = False  # that one got more than one cookie, and we don't know which counts


def check_after_logout(
    replayer: Replayer, first: LoggedOutCheck, after: list[Exchange]
) -> LogoutCheck:
    """Request private pages with the credentials from before the logout."""
    if not first.private:
        why = "no protected page was found that is different with your login"
        why = LOGIN_ENDED if first.session_ended else why
        return LogoutCheck(not_tested=replayer.limit.why(why))
    logout = next((e for e in after if _is_logout_request(e)), None)
    if logout is None:
        return LogoutCheck(not_tested=replayer.limit.why("no logout request was recorded"))

    check, why, still_open_pages = LogoutCheck(), NO_USE, []
    with replayer.limit.keep_results():
        for page in replayer.limit.each(first.private):
            # The app may have replaced the cookies right up to the logout itself.
            for exchange in after[: after.index(logout) + 1]:
                for name, value in exchange.request_headers:
                    if name.lower() == "cookie":
                        page.session.cookies.update(_cookies(value))
            answer = replayer.get(page.exchange.path, page.session.headers(page.exchange))
            still_open = answer is not None and same_page(answer, page.samples)
            if not still_open and (says_nothing(answer) or answer.unreadable):
                continue
            if not still_open and answer.ok:
                # A page can also change by itself, so this doesn't mean that it is closed.
                still_open = _has_our_text(page, answer, first.canary)
                if not still_open and not _is_for_visitors(replayer, page):
                    why = CHANGED
                    continue
            if still_open and _open_to_all(replayer, page, first.canary):
                why = "without a login, the pages look the same now"
                continue
            if still_open and not _needs_the_login(replayer, page, first.canary):
                why = NOT_THE_LOGIN
                continue
            check.tested += 1
            if still_open:
                still_open_pages.append(page)
                check.token_expires = token_expiry(page.session)
                if page.session.authorization:
                    check.credential = "Authorization"
    # The command opens the first one, so not a page where we took something out of the address.
    still_open_pages.sort(key=lambda page: page.path != page.exchange.path)
    check.still_open = [page.path for page in still_open_pages]
    # Only now, because an app can end the session if a header is not there.
    with replayer.limit.keep_results():
        for page in still_open_pages[:1]:
            sent = page.session.headers(page.exchange)

            def opens(names: set[str], page=page, sent=sent) -> bool:
                answer = replayer.get(page.path, [h for h in sent if h[0].lower() in names])
                return answer is not None and (
                    same_page(answer, page.samples) or _has_our_text(page, answer, first.canary)
                )

            check.needs = headers_for_command(check.credential, sent, opens)
            cookies = sum(len(_cookies(v)) for name, v in sent if name.lower() == "cookie")
            check.more_cookies = check.credential == "Cookie" and cookies > 1
    check.unanswered = len(first.private) - check.tested
    if not check.tested:
        check.not_tested = replayer.limit.why(why)
    return check


def _has_our_text(page: Private, answer: Answer, canary: str) -> bool:
    """Tell if our text is on this page, and not because it repeats the address or a cookie."""
    sent = [page.exchange.path, *page.session.cookies.values()]
    repeats = any(canary in unquote(text) for text in sent)
    return bool(canary) and not repeats and contains(answer, canary)


def _is_for_visitors(replayer: Replayer, page: Private) -> bool:
    """Tell if the old session now gets what a visitor gets, such as a login page."""
    before = replayer.get(page.path, page.headers)
    answer = replayer.get(page.exchange.path, page.session.headers(page.exchange))
    # A visitor's page can have the time on it. So look at it before and after, and not only once.
    after = replayer.get(page.path, page.headers)
    return None not in (before, answer, after) and same_page(answer, [before, after])


def _open_to_all(replayer: Replayer, page: Private, canary: str) -> bool:
    """Tell if everyone can see this page. Then it says nothing about the old session.

    If the login ended by itself, our newest samples can be of a login page that answers 200. And a
    public page can show another tip or quote each time. By chance, it can look different without
    a login in the first check, and be the same after the logout.
    """
    paths = [page.path, page.path]
    if _is_signed(page):
        paths.append(page.exchange.path)
    nobody = [replayer.get(path, page.headers) for path in paths]
    return any(
        answer and (same_page(answer, page.samples) or _has_our_text(page, answer, canary))
        for answer in nobody
    )


def _needs_the_login(replayer: Replayer, page: Private, canary: str) -> bool:
    """Tell if this page needs the old session, and not only a header that we left out without it.

    We don't know what that header is. If it opens this page by itself, it can be a login, or
    everyone can send it. Everyone may have the frame of a page, but only a login gives our text.
    """
    unknown = unknown_headers(page.exchange, page.headers)
    if not unknown:
        return True
    answer = replayer.get(page.path, [*page.headers, *unknown])
    if says_nothing(answer):
        return False
    return not same_page(answer, page.samples) or _has_our_text(page, answer, canary)


def _is_signed(page: Private) -> bool:
    """Tell if we only took a signature out of this address, and nothing that can be a session.

    A signed link works for everyone who has it, with or without a session.
    """
    base, _, query = page.exchange.path.partition("?")
    kept_base, _, kept = page.path.partition("?")
    removed = set(query.split("&")) - set(kept.split("&"))
    return (
        bool(removed)
        and base == kept_base
        and all(SIGNATURE.fullmatch(unquote(part.partition("=")[0])) for part in removed)
        and not any(secret in unquote(query) for secret in page.session.secrets)
    )


def _is_logout_request(exchange: Exchange) -> bool:
    if is_logout(exchange.path):
        return True
    if exchange.method == "DELETE" and re.search(r"session|token|auth", exchange.path):
        return True
    return any(
        name.lower() == "set-cookie" and _removes_cookie(value)
        for name, value in exchange.response_headers
    )


def _removes_cookie(set_cookie: str) -> bool:
    return bool(
        re.search(r"max-age=(0|-\d+)\b|expires=[^;]{0,40}\b(1970|1969)\b", set_cookie, re.I)
    )


def token_expiry(session: Session) -> float | None:
    """Return when a JWT expires. Such a token often keeps working until then."""
    for value in [(session.authorization or "").rpartition(" ")[2], *session.cookies.values()]:
        parts = value.split(".")
        if len(parts) != 3 or not value.startswith("eyJ"):
            continue
        try:
            payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
        except (ValueError, RecursionError):
            continue
        expires = payload.get("exp") if isinstance(payload, dict) else None
        # Some apps write milliseconds by mistake, and then it works for thousands of years.
        if type(expires) in (int, float) and 0 < expires < 1e11:
            return expires
    return None


# --- Check 5: another account -----------------------------------------------


@dataclass
class OtherAccountCheck:
    results: list[Result] = field(default_factory=list)  # only the pages that the other can open
    tested: int = 0  # private pages with our text in them
    unanswered: int = 0  # the ones that we know nothing about
    closed: list[str] = field(default_factory=list)  # the ones that stayed private
    not_tested: str | None = None  # why
    credential: str = "Cookie"  # the header that keeps the other account logged in


def check_other_account(
    replayer: Replayer, first: LoggedOutCheck, second: list[Exchange], *, canary: str
) -> OtherAccountCheck:
    """Request the private pages of the first account, logged in as the second one.

    `second` is what the second account did by itself: sign up and look around. If it came across
    our text there, the app shows everyone what the others make, and that can be on purpose.
    """
    session, gets_in = Session(second), False
    with replayer.limit.keep_results():
        gets_in = _gets_in(replayer, first, second, session)
    if not gets_in:
        why = replayer.limit.why("could not use the session of the second account")
        return OtherAccountCheck(not_tested=why)

    def shows(page: Protected, headers: list, answer: Answer | None, control: Answer):
        asked = replayer, page.path, headers, answer, canary
        if _only_asks_for_login(*asked, first.visitor_paths):
            return False
        return _shows_canary(*asked, first.login_pages, control=control)

    shared = any(e.canary_received for e in second)
    check, silent = OtherAccountCheck(), False
    in_commands = {}  # the first page of each finding, because only that one gets a command
    with replayer.limit.keep_results():
        for page in replayer.limit.each(first.protected):
            control = replayer.get(page.exchange.path, page.session.headers(page.exchange))
            silent = silent or says_nothing(control)
            # A page without our text can look the same for everyone, so it proves nothing.
            if control is None or not control.ok:
                continue
            page.session.learn(control.headers)
            if not contains(control, canary):
                continue
            headers = as_someone_else(page, second, session)
            answer = replayer.get(page.path, headers)
            if answer:
                session.learn(answer.headers)
            shown = shows(page, headers, answer, control)
            if shown is None:
                silent = True
                continue
            check.tested += 1
            if not shown:
                check.closed.append(page.path)
                continue
            if shared:
                verdict, reason = (
                    Verdict.REVIEW,
                    f"the second account also came across {canary} itself",
                )
            else:
                verdict, reason = Verdict.CONFIRMED, f"the second account can read {canary}"
            found = Result(page.path, verdict, reason, page.account)
            check.results.append(replace(found, picture=_is_picture(answer)))
            number = len(check.results) - 1
            # The report has another finding for addresses that nobody can guess.
            kind = not shared and is_secret(page.path)
            in_commands.setdefault(kind, (number, page, answer, control))
    if session.authorization:
        check.credential = "Authorization"
    # Only now, because an app can end the session if a header is not there.
    with replayer.limit.keep_results():
        for number, page, seen, control in replayer.limit.each(in_commands.values()):

            def opens(names: set[str], page=page, seen=seen, control=control) -> bool:
                sent = as_someone_else(page, second, session)
                sent = [header for header in sent if header[0].lower() in names]
                answer = replayer.get(page.path, sent)
                # An error can have our text too, if that is in the address.
                if answer is None or answer.status != seen.status or not contains(answer, canary):
                    return False
                if not same_page(answer, [seen]) and not shows(page, sent, answer, control):
                    return False
                session.learn(answer.headers)
                return True

            sent = as_someone_else(page, second, session)
            needs = headers_for_command(check.credential, sent, opens)
            check.results[number] = replace(check.results[number], needs=needs)
    known = {*check.closed, *(result.path for result in check.results)}
    check.unanswered = len({p.path for p in first.protected if p.has_canary} - known)
    if not check.tested:
        check.not_tested = replayer.limit.why(
            NO_USE if silent else "no private page had our test text in it"
        )
    return check


def _gets_in(
    replayer: Replayer, first: LoggedOutCheck, second: list[Exchange], session: Session
) -> bool:
    """Prove that we can send requests as the second account.

    If its session doesn't work, every page looks closed, and that would be a clean result for
    nothing. So first open a private page that this account also opened itself.
    """
    opened = {e.path for e in second}
    for page in [p for p in first.protected if p.exchange.path in opened][:5]:
        answer = replayer.get(page.path, as_someone_else(page, second, session))
        if answer:
            session.learn(answer.headers)
        nobody = [replayer.get(page.path, page.headers) for _ in range(2)]
        if any(map(says_nothing, nobody)):
            continue
        if answer and answer.ok and not same_page(answer, nobody):
            return True
        # A new account can see as little as a stranger with the public key. Then its token is
        # still a login if the app refuses one that we changed.
        if answer and answer.ok and session.authorization:
            sent = as_someone_else(page, second, session)
            changed = session.authorization[:-8] + secrets.token_hex(4)
            sent = [(n, changed if n == "Authorization" else v) for n, v in sent]
            refused = replayer.get(page.path, sent)
            if refused and refused.status in (401, 403):
                return True
    return False


# --- Check 6: well-known addresses ------------------------------------------


@dataclass
class WellKnownCheck:
    results: list[Result] = field(default_factory=list)  # only the ones that are open
    asked: int = 0
    closed: list[str] = field(default_factory=list)
    works: set[str] = field(default_factory=set)  # hosts that gave the pages a real answer


def _opened(exchanges: list[Exchange]) -> list[Exchange]:
    return [e for e in exchanges if e.method == "GET" and (e.status or 500) < 300]


def _is_no_use(status: int | None, headers: list[tuple[str, str]]) -> bool:
    """Tell if there was no answer, or one that says nothing about the address we asked for.

    Our proxy speaks HTTPS to a port that needs it. But HTTPS can also be on another port, or the
    port wants another name or a certificate from us. Then it refuses everything we ask, and all of
    it can still be open for others. So this is not the same as closed.
    """
    to_https = any(
        name.lower() == "location" and value.lower().startswith("https://")
        for name, value in headers
    )
    return status in (None, 400) or (status in REDIRECTS and to_https)


def check_well_known(
    replayer: Replayer, recorded: Recorded, others: dict[str, tuple[str, int]]
) -> WellKnownCheck:
    """Request a few addresses that nobody clicks on, but that scanners always try.

    Without any session, so this can't end the login. What the browser opened itself is left to
    check 1, so nothing is reported twice.

    `others` maps the addresses on localhost of the other parts of the app to their containers. We
    ask those too, also if the pages don't use them.
    """
    exchanges = [e for group in recorded.values() for e in group]
    before = before_login(recorded)
    # Check 1 calls these public and doesn't report them, so they are not left to that one. Only the
    # description of an API is often public on purpose, and then the pages of the app load it.
    public = {
        e.path
        for e in _opened(before)
        if KINDS.get(split_address(e.path)[1].partition("?")[0]) != Kind.API
    }
    paths = {e.path.partition("?")[0] for e in exchanges if e.path not in public}
    # A page can also try a port that doesn't work. The part that we open always does.
    works = {""} | {
        split_address(e.path)[0] for e in exchanges if not _is_no_use(e.status, e.response_headers)
    }
    # A container can have more than one address, so compare containers and ask each one once.
    opened = {(others.get(host, host), path) for host, path in map(split_address, paths)}
    hosts: dict[tuple[str, int] | str, str] = {}
    for host in [*sorted(works), *others]:
        hosts.setdefault(others.get(host, host), host)
    headers = without_login(before[0], []) if before else []
    check, pages = WellKnownCheck(works=works), None
    skipped = set()
    with replayer.limit.keep_results():
        for (container, host), address in replayer.limit.each(product(hosts.items(), ADDRESSES)):
            if host in skipped or (container, address.path) in opened:
                continue
            path = (f"http://{host}" if host else "") + address.path
            answer = replayer.get(path, headers)
            no_use = answer is None or _is_no_use(answer.status, answer.headers)
            if no_use and host not in works:
                if address == ADDRESSES[0]:
                    # Waiting for the other addresses can take minutes, and would tell us nothing.
                    skipped.add(host)
                continue
            if says_nothing(answer):
                continue
            hidden = answer.unreadable and answer.ok
            shows = None if hidden else what_it_shows(address, answer)
            if shows or hidden:
                # An app can show the same page on every address, also one with exactly this text.
                pages = pages or _KnownPages(replayer, before)
                if any(same_page(answer, samples) for samples in pages.like(path, headers)):
                    shows, hidden = None, False
            if hidden:
                replayer.limit.missed(UNREADABLE)
                continue
            check.asked += 1
            if not shows:
                check.closed.append(path)
                continue
            verdict = Verdict.CONFIRMED if address.kind == Kind.SOURCE else Verdict.REVIEW
            check.results.append(Result(path, verdict, shows, account=None))
    return check


# --- Check 7: a header that says who you are ---------------------------------


@dataclass(frozen=True)
class Believed:
    """Headers that the app believes from everyone, and the private pages that they open."""

    headers: Headers
    paths: list[str]


@dataclass
class LoginHeaderCheck:
    user: Believed | None = None  # headers that say who is asking
    place: Believed | None = None  # headers that say where the request comes from
    tried: int = 0  # private pages that answered every time
    unanswered: int = 0  # the ones that we know nothing about
    only_admin: bool = False  # we don't know what our own account is called
    not_tested: str | None = None  # why


def check_login_headers(
    replayer: Replayer, first: LoggedOutCheck, names: Iterable[str], *, canary: str
) -> LoginHeaderCheck:
    """Request private pages without a login, but with a header that says who is asking.

    `names` are the ones that our account has in the app. Only our text proves that a header works:
    an app can also use a name for something harmless, such as a greeting.
    """
    private = [page for page in first.protected if page.has_canary]
    if not private:
        why = replayer.limit.why("no private page had our test text in it")
        return LoginHeaderCheck(not_tested=why)
    # A page that repeats its address proves nothing, so first the ones that can't do that.
    private.sort(key=lambda page: canary in unquote(page.path))
    private = private[:5]
    names = usable(names)
    no_answer = set()

    def opens(page: Protected, extra: Headers) -> bool:
        if page.path in no_answer:
            return False
        headers = [*page.headers, *extra]
        answer = replayer.get(page.path, headers)
        asked = replayer, page.path, headers, answer, canary
        if _only_asks_for_login(*asked, first.visitor_paths):
            return False
        shown = _shows_canary(*asked, first.login_pages)
        if shown is None:
            no_answer.add(page.path)
        return bool(shown)

    check, limit = LoginHeaderCheck(only_admin=not names), replayer.limit
    with limit.keep_results():
        # Something else can have opened a page since the first check. Then it says nothing here.
        closed = [page for page in limit.each(private) if not opens(page, [])]
        check.user = _believed(limit, closed, who_is_asking(names), opens)
        # Apart, because some apps refuse everything from a place that they don't trust.
        check.place = _believed(limit, closed, from_this_computer(), opens)
        if not limit.error:
            check.tried = sum(page.path not in no_answer for page in closed)
    check.unanswered = len(private) - check.tried
    if not (check.tried or check.user or check.place):
        check.not_tested = replayer.limit.why("the private pages did not answer like before")
    return check


def _believed(
    limit: TimeLimit,
    pages: list[Protected],
    ways: list[Headers],
    opens: Callable[[Protected, Headers], bool],
) -> Believed | None:
    """Find headers that open these pages. If one is enough, return only that one."""
    found, paths = None, []
    with limit.keep_results():
        for page in pages:
            for headers in [found] if found else ways:
                if opens(page, headers):
                    paths.append(page.path)
                    if not found:
                        found = headers
                        found = next(([h] for h in headers if opens(page, [h])), headers)
                    break
    return Believed(found, paths) if found else None
