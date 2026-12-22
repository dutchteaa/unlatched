"""Load what the proxy recorded and split it by phase."""

import json
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field, fields
from pathlib import Path

REPLAYABLE_METHODS = ("GET", "HEAD")

BEFORE_LOGIN = "before login"
LOGGED_IN = "logged in"
AFTER_LOGOUT = "after logout"


@dataclass(frozen=True)
class Exchange:
    """One request and what the app answered. Bodies are never recorded."""

    started: float
    method: str
    path: str  # with the query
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
            return "can change something"
        if self.status == 101:
            return "live connection (WebSocket)"
        if self.status is None:
            return "no answer from the app"
        return None


@dataclass(frozen=True)
class Phase:
    """A part of the run. `account` says who was logged in, so there can be more than one."""

    name: str
    account: str | None
    started: float


@dataclass(frozen=True)
class Summary:
    total: int
    replayable: int  # unique requests
    skipped: dict[str, int]


def load_recording(path: Path) -> list[Exchange]:
    """Join the lines the proxy wrote for each request: one when it starts, more as it goes on."""
    if not path.exists():
        return []
    requests: dict[str, dict] = {}
    with path.open() as file:
        for line in file:
            # The proxy can be in the middle of writing the last line.
            if line.endswith("\n"):
                values = json.loads(line)
                requests.setdefault(values.pop("id"), {}).update(values)

    known = {f.name for f in fields(Exchange)}
    exchanges = []
    for values in requests.values():
        for name in ("request_headers", "response_headers"):
            values[name] = [(key, value) for key, value in values.get(name, [])]
        exchanges.append(Exchange(**{k: v for k, v in values.items() if k in known}))
    return sorted(exchanges, key=lambda e: e.started)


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


def summarize(exchanges: list[Exchange]) -> Summary:
    skipped = Counter(e.why_skipped for e in exchanges if e.why_skipped)
    changing = sorted({e.method for e in exchanges if e.method not in REPLAYABLE_METHODS})
    named = {
        f"{why} ({', '.join(changing)})" if why == "can change something" else why: count
        for why, count in skipped.items()
    }
    unique = {(e.method, e.path) for e in exchanges if not e.why_skipped}
    return Summary(len(exchanges), len(unique), named)
