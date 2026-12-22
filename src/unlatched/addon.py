"""mitmproxy addon. Runs inside the proxy container, so it can't import the rest of unlatched."""

import html
import os
import re
from urllib.parse import urlsplit

REPLAY_HEADER = "X-Unlatched-Replay"

BLOCKED_PAGE = """<!doctype html>
<title>Blocked by unlatched</title>
<h1>unlatched blocked a redirect</h1>
<p>The app tried to send your browser to <code>{target}</code>. That is not the sandbox, and it
could be your real app.</p>
<p>The app probably has this address in one of its settings. Stop this run, start again, and
replace that address when unlatched asks for it.</p>
"""


def leads_away(location: str, host: str) -> bool:
    """Tell if a browser that is on `host` would leave it by following this redirect.

    Another port on the same machine also counts, because the live app can be there.
    """
    # Browsers ignore these characters and read a backslash as a slash.
    location = re.sub(r"[\t\r\n]", "", location).strip("".join(map(chr, range(33))))
    location = location.replace("\\", "/")
    scheme = re.match(r"([a-z][a-z0-9+.-]*):", location, re.IGNORECASE)
    if scheme:
        if scheme[1].lower() not in ("http", "https"):
            return True
        # Browsers also accept `https:host` and `https:/host`.
        location = "//" + location[scheme.end() :].lstrip("/")
    elif not location.startswith("//"):
        return False
    try:
        netloc = urlsplit(location).netloc
    except ValueError:
        return True
    return netloc.lower() != host.lower()


class Unlatched:
    def __init__(self):
        name, _, port = os.environ["UNLATCHED_UPSTREAM"].rpartition(":")
        self.upstream = (name, int(port))

    def requestheaders(self, flow):
        # Remember replays, but don't let the app see that this is one.
        flow.metadata["replay"] = flow.request.headers.pop(REPLAY_HEADER, None) == "1"

    def server_connect(self, data):
        # The app can reach this proxy too. Never let it be a way to the internet.
        if data.server.address != self.upstream:
            data.server.error = "unlatched only connects to the app in the sandbox"

    def response(self, flow):
        location = flow.response.headers.get("Location")
        if location is None or flow.metadata["replay"]:
            return
        if leads_away(location, flow.request.headers.get("Host", "")):
            print(f"blocked a redirect to {location}", flush=True)
            page = BLOCKED_PAGE.format(target=html.escape(location))
            flow.response.status_code = 403
            flow.response.headers.pop("Location")
            flow.response.headers["Content-Type"] = "text/html; charset=utf-8"
            flow.response.headers.pop("Content-Encoding", None)
            flow.response.text = page


# mitmproxy looks for this name. The tests import this file without a proxy around it.
if "UNLATCHED_UPSTREAM" in os.environ:
    addons = [Unlatched()]
