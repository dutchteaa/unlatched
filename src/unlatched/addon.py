"""mitmproxy addon. Runs inside the proxy container, so it can't import the rest of unlatched."""

import asyncio
import html
import ipaddress
import json
import os
import re
import socket
import struct
import zlib
from collections.abc import Iterable
from urllib.parse import urlsplit

REPLAY_HEADER = "X-Unlatched-Replay"
OUR_PATH = "/__unlatched__/"

BLOCKED_PAGE = """<!doctype html>
<title>Blocked by unlatched</title>
<h1>unlatched blocked a redirect</h1>
<p>The app tried to send your browser to <code>{target}</code>. That is not the sandbox, and it
could be your real app.</p>
<p>The app probably has this address in one of its settings. Stop this run, start again, and
replace that address when unlatched asks for it.</p>
"""


def leads_away(location: str, host: str, places: Iterable[str] = ()) -> bool:
    """Tell if a browser that is on `host` would leave the sandbox by following this redirect.

    Another port on the same machine also counts, because the live app can be there. Only for the
    automatic browser, the addresses in `places` are all in the sandbox. It is on one of them.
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
    addresses = {netloc.lower(), host.lower()}
    return len(addresses) > 1 and not addresses <= set(places)


class Scanner:
    """Look for the canary in a response that comes in pieces, and count its size."""

    def __init__(self, canary: str):
        self.canary = canary.encode()
        self.size = 0
        self.found = False
        self.tail = b""

    def found_in(self, chunk: bytes) -> bool:
        """Return True once: for the chunk that completes the canary."""
        self.size += len(chunk)
        if self.found:
            return False
        # The canary can be split over two chunks, so keep the end of the last one.
        text = self.tail + chunk
        self.found = self.canary in text
        self.tail = text[-len(self.canary) + 1 :]
        return self.found


def canary_png(canary: str) -> bytes:
    """Draw a small image with the canary as a text comment."""

    def part(kind: bytes, body: bytes) -> bytes:
        checksum = zlib.crc32(kind + body)
        return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", checksum)

    side = 64
    row = b"\0" + b"\x2f\x6f\xb0" * side  # no filter, then one blue pixel after another
    return (
        b"\x89PNG\r\n\x1a\n"
        + part(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 2, 0, 0, 0))
        + part(b"tEXt", b"Comment\0" + canary.encode())
        + part(b"IDAT", zlib.compress(row * side))
        + part(b"IEND", b"")
    )


class Unlatched:
    def __init__(self):
        name, _, port = os.environ["UNLATCHED_UPSTREAM"].rpartition(":")
        self.upstream = (name, int(port))
        # Addresses on localhost that lead to a container, for an app in more than one part.
        places = json.loads(os.environ.get("UNLATCHED_PLACES", "{}"))
        self.places = {host: tuple(container) for host, container in places.items()}
        # We are also on a normal network, so only connect inside the network of the app.
        self.network = ipaddress.ip_network(os.environ["UNLATCHED_NETWORK"])
        self.checked = set()  # addresses of the app that we looked up, and that are in there
        self.canary = os.environ["UNLATCHED_CANARY"]
        self.files = {
            "/__unlatched__/canary.txt": ("text/plain; charset=utf-8", self.canary.encode()),
            "/__unlatched__/canary.png": ("image/png", canary_png(self.canary)),
        }
        # Open it now: if we can't record, the proxy must stop instead of losing requests.
        self.recording = open(os.environ["UNLATCHED_RECORDING"], "a", buffering=1)  # noqa: SIM115

    def record(self, flow, **values):
        """Add what we just learned about a request. `record.py` joins the lines by id."""
        if flow.metadata["record"]:
            self.recording.write(json.dumps({"id": flow.id, **values}) + "\n")

    async def find(self, container):
        """Return the address of a container, or None if it is not clear that it is in the sandbox.

        A name is not enough. If the app stops, the same name can lead to the user's live app.
        """
        try:
            found = await asyncio.get_running_loop().getaddrinfo(
                *container, family=socket.AF_INET, type=socket.SOCK_STREAM
            )
        except (OSError, UnicodeError):
            return None
        addresses = [address for *_, address in found]
        if not addresses or any(
            ipaddress.ip_address(ip) not in self.network for ip, _ in addresses
        ):
            return None
        self.checked.add(addresses[0])
        return addresses[0]

    async def requestheaders(self, flow):
        # Remember replays, but don't let the app see that this is one.
        replay = flow.request.headers.pop(REPLAY_HEADER, None) == "1"
        ours = flow.request.path.startswith(OUR_PATH)
        # With this, a browser only asks if a page may send the real request.
        question = "Access-Control-Request-Method" in flow.request.headers
        record = not (replay or ours or (flow.request.method == "OPTIONS" and question))
        flow.metadata.update(replay=replay, ours=ours, record=record, part="")
        host = flow.request.headers.get("Host", "")
        container = self.places.get(host.lower(), self.upstream)
        if container != self.upstream:
            flow.metadata["part"] = f"http://{host.lower()}"
        # For every request, because an app that starts again can get another address. Without an
        # address, `server_connect` refuses the request.
        if not ours and (address := await self.find(container)):
            flow.request.host, flow.request.port = address
            if "Host" in flow.request.headers:
                flow.request.headers["Host"] = host  # mitmproxy changes this one too
        # Compressed responses would hide the canary from us.
        flow.request.headers["Accept-Encoding"] = "identity"

    def request(self, flow):
        if flow.metadata["ours"]:
            self.serve_our_file(flow)
            return
        body = flow.request.get_content(strict=False) or b""
        self.record(
            flow,
            started=flow.request.timestamp_start,
            method=flow.request.method,
            # In full for another part of the app, because both can have the same path.
            path=flow.metadata["part"] + flow.request.path,
            request_headers=list(flow.request.headers.items(multi=True)),
            canary_sent=self.canary in flow.request.path or self.canary.encode() in body,
        )

    def serve_our_file(self, flow):
        from mitmproxy import http  # only exists inside the proxy container

        path = flow.request.path.partition("?")[0]
        if path not in self.files:
            flow.response = http.Response.make(404, "unlatched has no such file")
            return
        kind, content = self.files[path]
        name = self.canary + os.path.splitext(path)[1]
        headers = {"Content-Type": kind, "Content-Disposition": f'attachment; filename="{name}"'}
        flow.response = http.Response.make(200, content, headers)

    def server_connect(self, data):
        # The app can reach this proxy too. Never let it be a way to the internet. This is never a
        # name, because someone else could have that name by now.
        if data.server.address not in self.checked:
            data.server.error = "unlatched only connects to the app in the sandbox"

    def responseheaders(self, flow):
        self.record(
            flow,
            status=flow.response.status_code,
            response_headers=list(flow.response.headers.items(multi=True)),
        )
        if self.blocked_redirect(flow) or flow.response.status_code == 101:
            return
        # Without this, mitmproxy waits for the whole response and live updates never arrive.
        scanner = flow.metadata["scanner"] = Scanner(self.canary)

        def pass_on(chunk):
            if scanner.found_in(chunk):
                self.record(flow, canary_received=True)
            return chunk

        flow.response.stream = pass_on

    def response(self, flow):
        self.finish(flow)
        location = self.blocked_redirect(flow)
        if location is not None:
            print(f"blocked a redirect to {location}", flush=True)
            page = BLOCKED_PAGE.format(target=html.escape(location))
            flow.response.status_code = 403
            flow.response.headers.pop("Location")
            flow.response.headers["Content-Type"] = "text/html; charset=utf-8"
            # The automatic browser may be able to use that address (see browser.py).
            flow.response.headers["X-Unlatched-Blocked"] = location
            flow.response.headers.pop("Content-Encoding", None)
            flow.response.text = page

    def error(self, flow):
        # For example when the browser closes a page that still gets live updates.
        self.finish(flow)

    def finish(self, flow):
        scanner = flow.metadata.get("scanner")
        if scanner:
            self.record(flow, size=scanner.size)
        elif flow.response:
            self.record(flow, size=len(flow.response.raw_content or b""))

    def blocked_redirect(self, flow):
        """Return where this response leads, if that is outside the sandbox."""
        location = flow.response.headers.get("Location")
        if location is None or flow.metadata["replay"] or flow.metadata["ours"]:
            return None
        host = flow.request.headers.get("Host", "")
        return location if leads_away(location, host, self.places) else None


# mitmproxy looks for this name. The tests import this file without a proxy around it.
if "UNLATCHED_UPSTREAM" in os.environ:
    addons = [Unlatched()]
