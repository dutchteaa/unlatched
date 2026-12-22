import json
import os
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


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
        else:
            self.answer("hello from tiny")

    def redirect(self, target):
        self.send_response(302)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def answer(self, text):
        self.send_response(200)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
