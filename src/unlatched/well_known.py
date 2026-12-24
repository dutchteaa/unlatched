"""Addresses that scanners try first on every new server. Nothing here sends a request.

The list is fixed. An address gets in if it belongs to a tool or framework that many apps use, and
never because one app has it. Users can't add to it, because this is not a scanner.
"""

import re
from dataclasses import dataclass
from enum import Enum

from unlatched.classify import Answer


class Kind(Enum):
    SOURCE = "source code or settings"
    NUMBERS = "numbers about the server"
    INSIDE = "the inside of the app"
    API = "a description of the API"


@dataclass(frozen=True)
class Address:
    path: str
    kind: Kind
    proof: str  # what only the real thing has in it: a 200 alone is never enough
    what: str  # what we tell the user
    html: bool = False  # the real thing is a web page


GIT = "this is a git folder, which gives away the source code and its history"
API = r'\A(?=.*"(openapi|swagger)"\s*:)(?=.*"paths"\s*:)'
DESCRIPTION = "this describes the addresses of the app"

ADDRESSES = [
    Address("/.git/config", Kind.SOURCE, r"^\[core\]", GIT),
    Address("/.git/HEAD", Kind.SOURCE, r"\Aref: refs/", GIT),
    Address("/.env", Kind.SOURCE, "", "this has settings, such as"),
    Address("/metrics", Kind.NUMBERS, r"^# (HELP|TYPE) \w", "numbers for a monitoring tool"),
    Address("/debug/vars", Kind.NUMBERS, r'"memstats"\s*:', "numbers about memory and requests"),
    Address(
        *("/server-status", Kind.NUMBERS, "Server uptime"),
        *("the status page of the web server, which can show who opens what", True),
    ),
    Address("/actuator", Kind.INSIDE, r'"_links"\s*:', "a list of management pages"),
    Address("/actuator/env", Kind.INSIDE, r'"propertySources"\s*:', "the settings of the app"),
    Address("/debug/pprof/", Kind.INSIDE, "goroutine", "a page to look into the memory", True),
    Address("/phpinfo.php", Kind.INSIDE, r"PHP Version \d", "all settings of PHP", True),
    Address("/openapi.json", Kind.API, API, DESCRIPTION),
    Address("/swagger.json", Kind.API, API, DESCRIPTION),
    Address("/api-docs", Kind.API, API, DESCRIPTION),
]
KINDS = {address.path: address.kind for address in ADDRESSES}


def what_it_shows(address: Address, answer: Answer) -> str | None:
    """Tell what this answer gives away, or None if it is not the real thing."""
    text = answer.body.decode("latin-1")
    # Many apps show a web page on every address, and that page can even write about these things.
    if not answer.ok or (text.lstrip().startswith("<") and not address.html):
        return None
    if address.path == "/.env":
        # Only the names. The values can be real passwords, and people share reports.
        names = re.findall(r"^(?:export )?([A-Za-z_]\w*)=", text, re.MULTILINE)
        names = list(dict.fromkeys(names))
        return f"{address.what} {', '.join(names[:5])}" if len(names) > 1 else None
    return address.what if re.search(address.proof, text, re.MULTILINE | re.DOTALL) else None
