import base64
import hashlib
import html
import json
import os
import re
import socket
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SESSION = "session=letmein"
NOTES = []
FILES = {}

HOME = """<h1>hello from tiny</h1>
<script src="https://cdn.example.com/app.js"></script>
<p><a href="/login">Log in</a></p>"""

LOGIN = """<h1>Log in to tiny</h1>
<p>This is a test app. Any name and password works.</p>
<form method="post" action="/login">
<p><input name="name" placeholder="Name"></p>
<p><input name="password" type="password" placeholder="Password"></p>
<button>Log in</button>
</form>"""

LOGGED_IN = """<h1>Your notes</h1>
<ul>{notes}</ul>
<form method="post" action="/note"><input name="text"> <button>Add note</button></form>
<h1>Your files</h1>
<ul>{files}</ul>
<form method="post" action="/upload" enctype="multipart/form-data">
<input name="file" type="file" required> <button>Upload</button></form>
<hr>
<form method="post" action="/logout"><button>Log out</button></form>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/away":
            self.redirect(os.environ["APP_URL"] + "/login")
        elif self.path == "/elsewhere":
            self.redirect("https://live.example.com/login")
        elif self.path == "/inside":
            self.redirect("/")
        elif self.path == "/headers":
            self.answer(json.dumps(dict(self.headers.items())))
        elif self.path == "/cache":
            with urllib.request.urlopen(f"http://{os.environ['CACHE_HOST']}:9000/") as response:
                self.answer(f"cache says {response.status}")
        elif self.path == "/events":
            self.live_updates()
        elif self.path == "/ws":
            self.websocket()
        elif self.path == "/":
            self.page(HOME)
        elif self.path == "/login":
            self.page(LOGIN)
        elif self.path == "/notes" or self.path.startswith("/files/"):
            self.private()
        else:
            self.answer("hello from tiny")

    def private(self):
        name = urllib.parse.unquote(self.path.removeprefix("/files/"))
        if SESSION not in self.headers.get("Cookie", ""):
            self.page('<p>Please <a href="/login">log in</a> first.</p>', 401)
        elif self.path == "/notes":
            notes = "".join(f"<li>{html.escape(note)}</li>" for note in NOTES)
            files = "".join(
                f'<li><a href="/files/{urllib.parse.quote(name)}">{html.escape(name)}</a></li>'
                for name in FILES
            )
            self.page(LOGGED_IN.format(notes=notes, files=files))
        elif name in FILES:
            self.answer(FILES[name])
        else:
            self.answer("no such file", 404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/login":
            self.redirect("/notes", cookie=f"{SESSION}; Path=/; HttpOnly")
        elif self.path == "/logout":
            self.redirect("/login", cookie="session=; Path=/; Max-Age=0")
        elif self.path == "/upload":
            head, _, content = body.partition(b"\r\n\r\n")
            name = re.search(r'filename="([^"]*)"', head.decode())[1]
            FILES[name] = content[: content.rindex(b"\r\n--")]
            self.redirect("/notes")
        else:
            text = body.decode()
            NOTES.append(urllib.parse.parse_qs(text).get("text", [text])[0])
            self.redirect("/notes")

    def redirect(self, target, cookie=None):
        self.send_response(303 if self.command == "POST" else 302)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def page(self, body, status=200):
        self.answer(f"<!doctype html><title>tiny</title>{body}", status, "text/html")

    def answer(self, content, status=200, kind="text/plain"):
        data = content if isinstance(content, bytes) else content.encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def live_updates(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b"data: first\n\n")
        time.sleep(3)
        self.wfile.write(f"data: {NOTES}\n\n".encode())

    def websocket(self):
        """Accept a WebSocket, read one short message and send it back."""
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        self.protocol_version = "HTTP/1.1"
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        length = self.rfile.read(2)[1] & 127
        mask, data = self.rfile.read(4), self.rfile.read(length)
        text = bytes(byte ^ mask[i % 4] for i, byte in enumerate(data))
        self.wfile.write(bytes([0x81, length]) + text)
        self.close_connection = True


try:  # like an app that looks for updates
    socket.gethostbyname("updates.example.com")
except OSError:
    pass
ThreadingHTTPServer(("", 8000), Handler).serve_forever()
