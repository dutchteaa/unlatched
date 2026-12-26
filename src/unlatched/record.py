"""Load what the proxy and the DNS server wrote down, and split the requests by phase."""

import json
import re
from bisect import bisect_right
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import BinaryIO

from unlatched import addon
from unlatched.compose import APP_NETWORK, DNS_SERVICE, PROXY_SERVICE
from unlatched.sandbox import SandboxError, open_file

REPLAYABLE_METHODS = ("GET", "HEAD")

CHANGES = "can change something"
LIVE = "live connection (WebSocket)"

BEFORE_LOGIN = "before login"
SIGNING_IN = "signing in"
LOGGED_IN = "logged in"
AFTER_LOGOUT = "after logout"


class RecordingError(Exception):
    """The recording can't be used. The message is shown to the user."""


class NotOurNotes(SandboxError):
    """Our proxy or DNS server can't have written this file. An app that broke into one can."""


@dataclass(frozen=True)
class Exchange:
    """One request and what the app answered. Bodies are never recorded."""

    started: float
    method: str
    path: str  # with the query, and in full if it is on another port (see split_address)
    request_headers: list[tuple[str, str]] = field(default_factory=list)
    status: int | None = None  # None: the app never answered
    response_headers: list[tuple[str, str]] = field(default_factory=list)
    size: int | None = None
    canary_sent: bool = False
    canary_received: bool = False

    @property
    def sent_cookies(self) -> bool:
        return any(name.lower() == "cookie" for name, _ in self.request_headers)

    @property
    def why_skipped(self) -> str | None:
        """Return why this request is never replayed, or None if it can be."""
        if self.method not in REPLAYABLE_METHODS:
            return CHANGES
        # Socket.IO can do the same without a WebSocket. We don't test live connections.
        polling = "/socket.io/" in self.path and "transport=polling" in self.path
        if self.status == 101 or polling:
            return LIVE
        if self.status is None:
            return "no answer from the app"
        return None


def split_address(address: str) -> tuple[str, str]:
    """Split `http://localhost:8000/notes` into `localhost:8000` and `/notes`.

    Only other parts of the app have their host in front. For the part that we open it is empty.
    """
    if address.startswith("/"):
        return "", address
    host, slash, path = address.removeprefix("http://").partition("/")
    return host, slash + path


@dataclass(frozen=True)
class Phase:
    """A part of the run. `account` says who was logged in, so there can be more than one."""

    name: str
    account: str | None
    started: float


def _open_notes(path: Path) -> BinaryIO:
    """Open what the proxy or the DNS server wrote. An app that broke into one can replace it."""
    try:
        return open_file(path)
    except FileNotFoundError:
        raise
    except OSError:
        raise NotOurNotes(f"{path} is not a normal file anymore, so we don't read it.") from None


def _read_notes(path: Path) -> Iterator[dict]:
    left = addon.MAX_RECORDING + 1000  # after its maximum, the proxy writes one more short line
    with _open_notes(path) as notes:
        while line := notes.readline(left):
            left -= len(line)
            # The last line can be one that is still being written.
            if line.endswith(b"\n"):
                yield json.loads(line)
    if not left:
        raise NotOurNotes(f"{path} is too large, so we don't use it.")


@contextmanager
def _expect_our_notes(path: Path):
    """Turn whatever goes wrong with a strange line into one error, so the user keeps the report."""
    try:
        yield
    except (AttributeError, KeyError, RecursionError, TypeError, ValueError):
        raise NotOurNotes(f"{path} has a line that is not from us, so we don't use it.") from None


def load_recording(path: Path) -> list[Exchange]:
    """Join the lines the proxy wrote for each request: one when it starts, more as it goes on."""
    requests: dict[str, dict] = {}
    try:
        with _expect_our_notes(path):
            for values in _read_notes(path):
                if values.get("full"):
                    raise RecordingError(
                        "The app sent or got too many requests to keep them all, so we can't test "
                        "it. This can happen if a page keeps asking for something."
                    )
                requests.setdefault(values.pop("id"), {}).update(values)
            return sorted(map(_exchange, requests.values()), key=lambda e: e.started)
    except FileNotFoundError:
        return []


KINDS = {"started": (int, float), "status": int, "size": int}
KINDS |= dict.fromkeys(("canary_sent", "canary_received"), bool)


def _exchange(values: dict) -> Exchange:
    """Check every value here, because later a strange one would stop the whole run."""
    for name in ("request_headers", "response_headers"):
        values[name] = [(_text(key), _text(value)) for key, value in values.get(name, [])]
    for name in ("method", "path"):
        _text(values[name])
    for name, kind in KINDS.items():
        if name in values and not isinstance(values[name], kind):
            raise TypeError(name)
    known = {f.name for f in fields(Exchange)}
    return Exchange(**{k: v for k, v in values.items() if k in known})


def _text(value: str) -> str:
    """Return this, but only if it is a text that we can send and save. See `_raw` in replay.py."""
    value.encode("utf-8", "surrogateescape")
    return value


def split_by_phase(
    exchanges: Iterable[Exchange], phases: list[Phase]
) -> dict[Phase, list[Exchange]]:
    """Put each request in the phase it started in. `phases` must be in order."""
    starts = [phase.started for phase in phases]
    result = {phase: [] for phase in phases}
    for exchange in exchanges:
        index = max(bisect_right(starts, exchange.started) - 1, 0)
        result[phases[index]].append(exchange)
    return result


def what_is_missing(phase_name: str, exchanges: list[Exchange], canary: str) -> str | None:
    """Return what the user probably forgot in this phase, or None if it looks complete."""
    if not exchanges:
        return "Nothing was recorded in this step. Is the app open in your browser?"
    if phase_name == LOGGED_IN and not any(e.canary_sent or e.canary_received for e in exchanges):
        return f"unlatched did not see {canary} yet. Without it, a leak can't be confirmed."
    return None


# --- Servers that the app tried to contact ----------------------------------

# The automatic browser types addresses such as https://example.com in forms itself.
TYPED_BY_US = "example.com"
MORE_NAMES = ""  # in place of a service in the answer of `load_lookups`: its list was full


@dataclass(frozen=True)
class Contacted:
    """Names of other servers. The sandbox has no internet, so nobody ever answered."""

    services: dict[str, list[str]]  # what each container looked up
    pages: list[str] | None  # what the pages load from, or None if we could not see that
    more: bool = False  # True: there were more names than we write down


def load_lookups(path: Path, run_id: str, own_names: set[str]) -> dict[str, list[str]]:
    """Return the names that each service looked up, without the names of the containers."""
    our_browser = f"unlatched-{run_id}-browser.unlatched-{run_id}_{APP_NETWORK}"
    found: dict[str, set[str]] = {}
    full = False
    with _expect_our_notes(path):
        for entry in _read_notes(path):
            if entry.get("full"):
                full = True
                continue
            name = entry["name"].rstrip(".").lower()
            # `.arpa` asks for the name that belongs to an address, so it is not a server.
            if name in own_names or name.endswith(".arpa"):
                continue
            # What the pages load is a line of its own in the report (see `Contacted`).
            if entry["who"] == our_browser:
                continue
            # Docker calls a container `unlatched-<run>-<service>-<number>.<network>`.
            container = re.match(rf"unlatched-{run_id}-([\w.-]+)-\d+\.", entry["who"], re.ASCII)
            service = container[1] if container else "another container"
            if service not in (PROXY_SERVICE, DNS_SERVICE):  # our questions, not those of the app
                found.setdefault(service, set()).add(name)
    services = {service: server_names(names) for service, names in sorted(found.items())}
    services = {service: names for service, names in services.items() if names}
    return {**services, MORE_NAMES: []} if full else services


def server_names(names: Iterable[str]) -> list[str]:
    """Clean up names for the report. They come from the app, so they can hold anything."""
    clean = {re.sub(r"[^a-z0-9._-]", "?", name.lower()) for name in names}
    # A name without a dot can only be another container.
    return sorted(name for name in clean if "." in name and name != TYPED_BY_US)
