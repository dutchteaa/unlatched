"""mitmproxy addon. Runs inside the proxy container, so it can't import the rest of unlatched."""

import asyncio
import hashlib
import html
import ipaddress
import json
import os
import re
import socket
import ssl
import struct
import zlib
from collections.abc import Iterable
from contextlib import suppress
from urllib.parse import urlsplit

REPLAY_HEADER = "X-Unlatched-Replay"  # on our own requests, with a value made from the secret
ANSWER_HEADER = "X-Unlatched-Answer"  # on the answers to those, with the secret itself
HTTPS_HEADER = "X-Unlatched-Https"
BLOCKED_HEADER = "X-Unlatched-Blocked"
OUR_PATH = "/__unlatched__/"
OPEN_PATH = OUR_PATH + "open"  # with this, we let people use the app in their own browser
REDIRECTS = (301, 302, 303, 307, 308)
PROBE_TIMEOUT = 2.0
MAX_RECORDING = 100 * 1024 * 1024  # bytes. A normal run needs about 1 MB
# What a browser sends as `Host` if it is on this computer. The port can be any, because people
# choose their own with `ssh -L`. A website can make its own name lead here too, but not these.
OUR_HOST = re.compile(r"(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?", re.IGNORECASE)
# The same, as the start of an address.
OUR_PAGE = re.compile(rf"https?://{OUR_HOST.pattern}(/.*)?", re.IGNORECASE | re.DOTALL)
# What Docker calls the automatic browser: its name, and then the network of the app in this run.
OUR_BROWSER = re.compile(r"(unlatched-[0-9a-f]{12})-browser\.\1_app")

BLOCKED_PAGE = """<!doctype html>
<title>Blocked by unlatched</title>
<h1>unlatched blocked a redirect</h1>
<p>The app tried to send your browser to <code>{target}</code>. That is not the sandbox, and it
could be your real app.</p>
<p>The app probably has this address in one of its settings. Stop this run, start again, and
replace that address when unlatched asks for it.</p>
"""


def request_value(secret: str) -> str:
    """Return what we send with our own requests, in place of the secret.

    If our proxy stops, another program can get its port and our next request. From this, it can't
    work out the secret that we expect back.
    """
    return hashlib.sha256(b"ask" + secret.encode()).hexdigest()


def browser_value(secret: str) -> str:
    """Return what the automatic browser sends in place of the secret.

    It has pages of the app in it, so it can lose this. That only lets the app keep a request out of
    the recording. Nobody can work out the secret from it, or make an answer look like ours.
    """
    return hashlib.sha256(secret.encode()).hexdigest()


def stay_on_http(policy: str) -> str:
    """Take `upgrade-insecure-requests` out of a `Content-Security-Policy`.

    It lets a browser change addresses to https://, and ours always starts with http://.
    """
    return re.sub(r"(^|[;,])\s*upgrade-insecure-requests\s*(?=[;,]|$)", r"\1", policy, flags=re.I)


def refresh_target(value: str) -> str:
    """Return the address in a `Refresh` header, such as `0; url=/login`. It can be empty."""
    found = re.match(r"\s*[\d.]*\s*[;,]?\s*(?:url\s*=\s*)?(['\"]?)(.*)", value, re.I | re.S)
    quote, target = found.groups()
    return target.partition(quote)[0] if quote else target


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


def from_another_website(headers) -> bool:
    """Tell if a browser sends this for a page of another website, which can be open next to ours.

    A website can't change these headers. For a browser, `localhost` and `127.0.0.1` are different
    websites too, but both are the app here.
    """
    page = headers.get("Origin") or headers.get("Referer", "")
    site = headers.get("Sec-Fetch-Site")
    if page == "null":
        # The browser hides where this comes from. That can be a form of the app itself.
        return site not in ("same-origin", "same-site")
    if page:  # not every browser sends `Sec-Fetch-Site`, and Chromium doesn't for a WebSocket
        return not OUR_PAGE.fullmatch(page)
    # A website can let Chromium open a page early. That says "none", like an address that you type.
    return site == "cross-site" or (site == "none" and "Sec-Purpose" in headers)


def may_have_body(request) -> bool:
    """Tell if something comes after the headers. Only with HTTP/2, they don't have to say so."""
    size = request.headers.get("Content-Length", "0")
    return size != "0" or "Transfer-Encoding" in request.headers or request.is_http2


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


def _is_no_use(response) -> bool:
    """Tell if a plain-HTTP answer looks like a container that only speaks HTTPS."""
    if response.status_code == 400:
        return True
    location = response.headers.get("Location", "")
    return response.status_code in REDIRECTS and location.lower().startswith("https://")


def _rewrite_scheme(value: str, old: str, new: str, hosts: set[str]) -> str:
    """Change `old://host...` to `new://host...`, but only for hosts in `hosts`."""
    if not value.lower().startswith(f"{old}://"):
        return value
    try:
        netloc = urlsplit(value).netloc
    except ValueError:
        return value
    return new + value[len(old) :] if netloc.lower() in hosts else value


class Unlatched:
    def __init__(self):
        name, _, port = os.environ["UNLATCHED_UPSTREAM"].rpartition(":")
        self.upstream = (name, int(port))
        # Addresses on localhost that lead to a container, for an app in more than one part.
        places = json.loads(os.environ.get("UNLATCHED_PLACES", "{}"))
        self.places = {host: tuple(container) for host, container in places.items()}
        # We are also on a normal network, so only connect inside the network of the app.
        self.network = ipaddress.ip_network(os.environ["UNLATCHED_NETWORK"])
        # Addresses of the app that we looked up and that are in there, each with its name.
        self.checked: dict[tuple[str, int], str] = {}
        self.secret = os.environ["UNLATCHED_SECRET"]
        if not self.secret:
            raise ValueError("without a secret, every request would look like ours")
        # While the automatic browser does the work, nobody else belongs here.
        self.only_browser = bool(os.environ.get("UNLATCHED_ONLY_BROWSER"))
        self.use_canary(os.environ["UNLATCHED_CANARY"])
        # Per container: "http", "https", or missing when not known yet.
        self.schemes: dict[tuple[str, int], str] = {}
        self._locks: dict[tuple[str, int], asyncio.Lock] = {}
        # Open it now: if we can't record, the proxy must stop instead of losing requests.
        self.recording = open(os.environ["UNLATCHED_RECORDING"], "a", buffering=1)  # noqa: SIM115
        self.recorded = 0  # bytes

    def use_canary(self, canary: str):
        self.canary = canary
        self.files = {
            "/__unlatched__/canary.txt": ("text/plain; charset=utf-8", canary.encode()),
            "/__unlatched__/canary.png": ("image/png", canary_png(canary)),
        }

    def running(self):
        from mitmproxy import ctx  # only exists inside the proxy container

        # Apps often make their own certificates. Turning off verification is safe here, because we
        # don't use it to know who answers: `find` only accepts addresses in the network of the app.
        ctx.options.ssl_insecure = True

    async def speaks_tls(self, container: tuple[str, int]) -> bool:
        """Try one TLS handshake with a container in this run."""
        address = await self.find(container)
        if not address:
            return False
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        try:
            _, writer = await asyncio.wait_for(
                asyncio.open_connection(*address, ssl=context, server_hostname=container[0]),
                timeout=PROBE_TIMEOUT,
            )
        except (OSError, TimeoutError, ValueError):  # a strange name can't be in a handshake
            return False
        writer.close()
        with suppress(OSError, TimeoutError):
            await asyncio.wait_for(writer.wait_closed(), timeout=0.5)
        return True

    async def _check_https(self, container: tuple[str, int], *, had_answer: bool) -> bool:
        """Probe once whether `container` speaks TLS, and remember the result."""
        async with self._locks.setdefault(container, asyncio.Lock()):
            if container in self.schemes:
                return self.schemes[container] == "https"
            if await self.speaks_tls(container):
                self.schemes[container] = "https"
                return True
            if had_answer:
                self.schemes[container] = "http"
            return False

    def record(self, flow, **values):
        """Add what we just learned about a request. `record.py` joins the lines by id."""
        if not flow.metadata["record"] or self.recorded > MAX_RECORDING:
            return
        line = json.dumps({"id": flow.id, **values}) + "\n"
        self.recorded += len(line)
        # `record.py` stops the run at this line, because a part looks like a complete test.
        full = self.recorded > MAX_RECORDING
        self.recording.write(json.dumps({"id": "full", "full": True}) + "\n" if full else line)

    async def find(self, container):
        """Return the address of a container, or None if it is not clear that it is in the sandbox.

        A name is not enough. If the app stops, the same name can lead to the user's live app. So
        everything that connects has to use the address from here.
        """
        if container not in (self.upstream, *self.places.values()):
            return None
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
        self.checked[addresses[0]] = container[0]
        return addresses[0]

    def is_outside(self, address: str) -> bool:
        """Tell if this is someone's own browser, or our own request. Those never have IPv6."""
        found = ipaddress.ip_address(address)
        return found.version == 4 and found not in self.network

    async def client_connected(self, client):
        """Refuse the containers of the app, which can also find us.

        Everything that comes in goes in the recording. The app could ask for a private page itself
        before the login, and then we would take that page for a public one.
        """
        address = client.peername[0]
        if self.is_outside(address):
            return
        name = ""
        with suppress(OSError):  # Docker doesn't know this address
            loop = asyncio.get_running_loop()
            name = (await loop.run_in_executor(None, socket.gethostbyaddr, address))[0]
        if not OUR_BROWSER.fullmatch(name):
            client.error = "unlatched only answers browsers"

    async def requestheaders(self, flow):
        # Remember replays, but don't let the app see that this is one.
        sent = flow.request.headers.pop(REPLAY_HEADER, "")
        replay = sent == request_value(self.secret)
        host = flow.request.headers.get("Host", "")
        refused = ""
        if not OUR_HOST.fullmatch(host):
            refused = "unlatched only answers on localhost and 127.0.0.1"
        elif not flow.request.path.startswith("/"):
            refused = "unlatched only answers addresses that start with /"
        elif (
            not replay
            and (self.only_browser or from_another_website(flow.request.headers))
            and self.is_outside(flow.client_conn.peername[0])
        ):
            # Another program or website could open private pages, make an account or log out, and
            # we would think that it was our own browser or the user.
            refused = "unlatched does not answer other websites. Type this address yourself"
            if self.only_browser:
                refused = "unlatched is testing this app now, and only its own browser can use it"
        ours = bool(refused) or flow.request.path.startswith(OUR_PATH)
        # With this, a browser only asks if a page may send the real request.
        question = "Access-Control-Request-Method" in flow.request.headers
        from_us = replay or sent == browser_value(self.secret)
        record = not (from_us or ours or (flow.request.method == "OPTIONS" and question))
        container = self.places.get(host.lower(), self.upstream)
        https = not ours and self.schemes.get(container) == "https"
        flow.metadata.update(
            replay=replay,
            refused=refused,
            ours=ours,
            record=record,
            part="",
            container=container,
            https=https,
        )
        if container != self.upstream:
            flow.metadata["part"] = f"http://{host.lower()}"
        # For every request, because an app that starts again can get another address. Without an
        # address, `server_connect` refuses the request.
        if not ours and (address := await self.find(container)):
            flow.request.host, flow.request.port = address
            if "Host" in flow.request.headers:
                flow.request.headers["Host"] = host  # mitmproxy changes this one too
        if https:
            flow.request.scheme = "https"
        # Compressed responses would hide the canary from us.
        flow.request.headers["Accept-Encoding"] = "identity"
        if ours:  # these never go to the app
            if may_have_body(flow.request):
                # We never need it, and mitmproxy would keep all of it in its memory first. So this
                # visitor gets no message.
                flow.kill()
            return  # `request` answers the others
        # Not in `request`, because an upload is already on its way to the app by then.
        self.record(
            flow,
            started=flow.request.timestamp_start,
            method=flow.request.method,
            # In full for another part of the app, because both can have the same path.
            path=flow.metadata["part"] + flow.request.path,
            request_headers=list(flow.request.headers.items(multi=True)),
            canary_sent=self.canary in flow.request.path,
        )
        if flow.metadata["https"]:
            # The app thinks it is on https:// and may refuse forms from http://. Rewrite after
            # recording so the recording keeps what the browser really sent.
            host = flow.request.headers.get("Host", "").lower()
            https_places = {h for h, c in self.places.items() if self.schemes.get(c) == "https"}
            hosts = {h for h in (host, *https_places) if h}
            for name in ("Origin", "Referer"):
                if name in flow.request.headers:
                    flow.request.headers[name] = _rewrite_scheme(
                        flow.request.headers[name], "http", "https", hosts
                    )
        # Without this, mitmproxy keeps a whole upload in its memory, and a very large one stops it.
        # A packed one can only be searched in one piece.
        if "Content-Encoding" not in flow.request.headers:
            flow.request.stream = self.search(flow, "canary_sent", Scanner(self.canary))

    def request(self, flow):
        if flow.metadata["ours"]:
            self.serve_our_file(flow)
            return
        # Only the ones that we didn't pass on in parts are still here.
        if self.canary.encode() in (flow.request.get_content(strict=False) or b""):
            self.record(flow, canary_sent=True)

    def serve_our_file(self, flow):
        from mitmproxy import http  # only exists inside the proxy container

        if flow.metadata["refused"]:
            flow.response = http.Response.make(403, flow.metadata["refused"])
            return
        path, _, canary = flow.request.path.partition("?")
        # Not with a GET, because an app can choose where our replays go.
        if path == OPEN_PATH and flow.metadata["replay"] and flow.request.method == "POST":
            self.only_browser = False
            if canary:
                self.use_canary(canary)
            flow.response = http.Response.make(200, "everyone on this computer can come in now")
            return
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
            return
        # An app with HTTPS can choose its certificate by this name. Without it, it sees none.
        data.server.sni = self.checked[data.server.address]

    async def responseheaders(self, flow):
        container = flow.metadata.get("container")
        if (
            not flow.metadata["ours"]
            and not flow.metadata["https"]
            and container
            and self.schemes.get(container) != "http"
        ):
            if not _is_no_use(flow.response):
                self.schemes.setdefault(container, "http")
            elif await self._check_https(container, had_answer=True):
                # Tell whoever is waiting to ask again; the next request will use HTTPS. This is
                # the same as when mitmproxy gets no answer, so without the header of an answer.
                flow.response.headers.clear()
                self.replace(flow, 502, "switching to HTTPS", Server="mitmproxy")
                return
        # Never let an app forge our own headers.
        for name in (HTTPS_HEADER, ANSWER_HEADER, BLOCKED_HEADER):
            flow.response.headers.pop(name, None)
        if flow.metadata["https"]:
            host = flow.request.headers.get("Host", "").lower()
            own_hosts = {h for h in (host, *self.places) if h}
            for name in ("Location", "Access-Control-Allow-Origin"):
                if name in flow.response.headers:
                    flow.response.headers[name] = _rewrite_scheme(
                        flow.response.headers[name], "https", "http", own_hosts
                    )
            if refresh := flow.response.headers.get("Refresh"):
                target = refresh_target(refresh)
                target_on_http = _rewrite_scheme(target, "https", "http", own_hosts)
                flow.response.headers["Refresh"] = refresh.replace(target, target_on_http)
        self.record(
            flow,
            status=flow.response.status_code,
            response_headers=list(flow.response.headers.items(multi=True)),
        )
        if flow.metadata["replay"]:
            # Proof that this comes through our proxy. The browser never gets it, because a script
            # on a page could read it there.
            flow.response.headers[ANSWER_HEADER] = self.secret
            if flow.metadata["https"]:
                flow.response.headers[HTTPS_HEADER] = "1"
        if policies := flow.response.headers.get_all("Content-Security-Policy"):
            flow.response.headers.set_all("Content-Security-Policy", [*map(stay_on_http, policies)])
        if (location := self.blocked_redirect(flow)) is not None:
            print(f"blocked a redirect to {location}", flush=True)
            for name in ("Location", "Refresh", "Content-Encoding", "Transfer-Encoding"):
                flow.response.headers.pop(name, None)
            flow.response.headers[BLOCKED_HEADER] = location  # see browser.py
            page = BLOCKED_PAGE.format(target=html.escape(location))
            self.replace(flow, 403, page, Content_Type="text/html; charset=utf-8")
            return
        if flow.response.status_code == 101:
            return
        # Without this, mitmproxy waits for the whole response and live updates never arrive.
        scanner = flow.metadata["scanner"] = Scanner(self.canary)
        flow.response.stream = self.search(flow, "canary_received", scanner)

    def search(self, flow, name, scanner):
        """Return what mitmproxy has to do with each part: pass it on, and look for the canary."""

        def pass_on(chunk):
            if scanner.found_in(chunk):
                self.record(flow, **{name: True})
            return chunk

        return pass_on

    def replace(self, flow, status, page, **headers):
        """Send this page and not the one of the app. That one can be endless, so never keep it."""
        content = page.encode()
        flow.response.status_code = status
        flow.response.reason = "Blocked" if status == 403 else "Bad Gateway"
        headers = {"Content_Type": "text/plain; charset=utf-8", **headers}
        for name, value in headers.items():
            flow.response.headers[name.replace("_", "-")] = value
        flow.response.headers["Content-Length"] = str(len(content))
        # An answer to HEAD never has a page.
        waiting = flow.metadata["page"] = [] if flow.request.method == "HEAD" else [content]
        flow.response.stream = lambda chunk: waiting.pop() if waiting else b""

    def response(self, flow):
        self.finish(flow)
        # Without a page of the app, there was nothing to replace while it came in.
        if waiting := flow.metadata.get("page"):
            flow.response.content = waiting.pop()

    async def error(self, flow):
        # For example when the browser closes a page that still gets live updates.
        self.finish(flow)
        container = flow.metadata.get("container")
        if (
            not flow.metadata.get("ours")
            and flow.response is None
            and container
            and container not in self.schemes
        ):
            await self._check_https(container, had_answer=False)

    def finish(self, flow):
        scanner = flow.metadata.get("scanner")
        if scanner:
            self.record(flow, size=scanner.size)
        elif flow.response:
            self.record(flow, size=len(flow.response.raw_content or b""))

    def blocked_redirect(self, flow):
        """Return where this response leads, if that is outside the sandbox."""
        if flow.metadata["replay"] or flow.metadata["ours"]:
            return None
        host = flow.request.headers.get("Host", "")
        refresh = map(refresh_target, flow.response.headers.get_all("Refresh"))
        # Browsers ignore this one if the answer is not a redirect, such as a 201 for a new note.
        status = flow.response.status_code
        # But `curl -L` does with every 3xx, and the report can have such a command.
        curl = flow.request.headers.get("User-Agent", "").lower().startswith("curl/")
        follows = status in REDIRECTS or (curl and 300 <= status < 400)
        targets = [*(flow.response.headers.get_all("Location") if follows else []), *refresh]
        return next((t for t in targets if leads_away(t, host, self.places)), None)


# mitmproxy looks for this name. The tests import this file without a proxy around it.
if "UNLATCHED_UPSTREAM" in os.environ:
    addons = [Unlatched()]
