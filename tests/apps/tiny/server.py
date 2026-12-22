import base64
import hashlib
import json
import os
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SESSION = "session=letmein"
NOTES = []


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
        elif self.path == "/notes":
            if SESSION in self.headers.get("Cookie", ""):
                self.answer("\n".join(NOTES))
            else:
                self.answer("log in first", 401)
        else:
            self.answer("hello from tiny")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        if self.path == "/login":
            self.answer("welcome", cookie=SESSION)
        elif self.path == "/logout":
            self.answer("bye", cookie="session=; Max-Age=0")
        else:
            NOTES.append(body)
            self.answer("saved")

    def redirect(self, target):
        self.send_response(302)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def answer(self, text, status=200, cookie=None):
        self.send_response(status)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())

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


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
