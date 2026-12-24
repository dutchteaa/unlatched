"""Headers that say who is asking, or from where. Nothing here sends a request.

A login page in front of an app, such as a reverse proxy, uses these to tell the app who logged in.
If the app believes them from everyone, then anyone can say that they are you.

The list is fixed. A header gets in if it belongs to a proxy or login tool that many apps support,
and never because one app has it. Users can't add to it, because this is not a scanner.
"""

import re
from collections.abc import Iterable
from enum import Enum


class Kind(Enum):
    NAME = "the name of the user"
    EMAIL = "the email address of the user"
    PLACE = "where the request comes from"


HEADERS = {
    "Remote-User": Kind.NAME,
    "X-Remote-User": Kind.NAME,
    "X-Forwarded-User": Kind.NAME,
    "X-Forwarded-Preferred-Username": Kind.NAME,
    "X-Forwarded-Email": Kind.EMAIL,
    "X-Auth-Request-User": Kind.NAME,
    "X-Auth-Request-Email": Kind.EMAIL,
    "X-WebAuth-User": Kind.NAME,
    "X-Forwarded-For": Kind.PLACE,
    "X-Real-IP": Kind.PLACE,
}

Headers = list[tuple[str, str]]


def usable(names: Iterable[str]) -> list[str]:
    """Leave out names that can't be in a header, such as one with an accent or a new line."""
    return [name for name in names if re.fullmatch(r"[!-~]([ -~]*[!-~])?", name)]


def who_is_asking(names: list[str]) -> list[Headers]:
    """Return the headers to try, all at once for each name of our account and for `admin`."""
    email = next((name for name in names if "@" in name), "")
    # We don't know the address of `admin`, so that one only gets the headers for a name.
    users = {**dict.fromkeys(names, email), **({} if "admin" in names else {"admin": ""})}
    return [
        _fill({Kind.NAME: name, **({Kind.EMAIL: address} if address else {})})
        for name, address in users.items()
    ]


def from_this_computer() -> list[Headers]:
    return [_fill({Kind.PLACE: "127.0.0.1"})]


def _fill(values: dict[Kind, str]) -> Headers:
    return [(name, values[kind]) for name, kind in HEADERS.items() if kind in values]
