"""An app where nobody gets in. Its pages repeat its settings, and everything that you fill in."""

import os
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

SITE, MOTTO = os.environ["SITE_NAME"], os.environ["MOTTO"]


def form(action, button, error=""):
    return f"""<!doctype html><title>{SITE}</title>
<p class="error">{escape(error)}</p>
<form method="post" action="{action}">
  <label>Email for {SITE.upper()} <input name="email" type="text"></label>
  <label>Password for {MOTTO} <input name="password" type="password"></label>
  <button>{button} {SITE.replace(" ", "-").lower()}</button>
</form>
<a href="/login?from={MOTTO}">Log in</a> <a href="/signup/{MOTTO}">Sign up</a>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        sign_up = self.path.startswith("/signup")
        self.answer(form("/signup", "Join") if sign_up else form("/login", "Enter"))

    def do_POST(self):
        length = int(self.headers["Content-Length"])
        sent = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
        filled_in = f"{sent.get('email')} {sent.get('password')}"
        if self.path == "/signup":
            error = f"Password needs a symbol @someone ``` {SITE}, not {filled_in}"
            self.answer(form("/signup", "Join", error))
        else:
            self.answer(form("/login", "Enter", f"Wrong password: {filled_in}"))

    def answer(self, page):
        body = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
