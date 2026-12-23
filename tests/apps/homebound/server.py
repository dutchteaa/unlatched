"""An app that only works on its own address, `http://localhost:3000`.

Every other address is sent there, its pages load their script from there, and it refuses forms that
come from another address. It has one bug: anyone can read a plan.
"""

import os
import re
import secrets
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

HOST = f"{os.environ['APP_DOMAIN']}:{os.environ['APP_PORT']}"
OWN = f"http://{HOST}"
USERS, SESSIONS, PLANS = {}, set(), []

# Without this script, there is no form to log in with.
SCRIPT = """document.body.innerHTML += document.querySelector("template").innerHTML;"""
# Browsers keep this one, and then only ask if it is still the same.
LOGO = '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><circle r="9"/></svg>'
WELCOME = f"""<img src="{OWN}/logo.svg"><template><form method="post" action="{OWN}/login">
<input name="username" placeholder="Username">
<input type="password" name="password" placeholder="Password">
<button>Sign in</button> <button formaction="{OWN}/register">Register</button></form></template>
<script src="{OWN}/app.js"></script>"""
HOME = f"""<img src="{OWN}/logo.svg"><form method="post" action="{OWN}/plans"><input name="title" placeholder="Title">
<button>Add</button></form>{{plans}}<p><a href="{OWN}/account">Account</a></p>
<form method="post" action="{OWN}/logout"><button>Log out</button></form>"""


class Handler(BaseHTTPRequestHandler):
    def logged_in(self):
        match = re.search(r"session=(\w+)", self.headers.get("Cookie", ""))
        return bool(match) and match[1] in SESSIONS

    def do_GET(self):
        number = re.fullmatch(r"/plans/(\d+)", self.path)
        if self.headers.get("Host") != HOST:
            self.go(self.path)
        elif self.path == "/app.js":
            self.answer(SCRIPT, kind="text/javascript")
        elif self.path == "/logo.svg":
            same = self.headers.get("If-None-Match") == '"logo-1"'
            headers = [("ETag", '"logo-1"'), ("Cache-Control", "no-cache")]
            self.answer("" if same else LOGO, 304 if same else 200, headers, "image/svg+xml")
        elif number and int(number[1]) < len(PLANS):
            self.answer(f"<h1>{escape(PLANS[int(number[1])])}</h1>")  # the bug
        elif self.path == "/" and not self.logged_in():
            self.answer(WELCOME)
        elif self.path == "/":
            links = [f'<p><a href="{OWN}/plans/{n}">{escape(t)}</a>' for n, t in enumerate(PLANS)]
            self.answer(HOME.format(plans="".join(links)))
        elif not self.logged_in():
            self.go("/")
        elif self.path == "/account":
            self.answer("<h1>Your account</h1>")
        else:
            self.answer("Not found", 404)

    def do_POST(self):
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        name, password, title = (
            form.get(field, [""])[0] for field in ("username", "password", "title")
        )
        cookie = None
        if self.headers.get("Origin") != OWN:
            self.answer("This form comes from another address", 403)
            return
        # Only the first visitor can make an account.
        if self.path == "/register" and name and password and not USERS:
            USERS[name] = password
        if self.path in ("/register", "/login") and password and USERS.get(name) == password:
            session = secrets.token_hex(16)
            SESSIONS.add(session)
            cookie = f"session={session}; Path=/; HttpOnly"
        elif self.path == "/plans" and self.logged_in() and title:
            PLANS.append(title)
        elif self.path == "/logout" and self.logged_in():
            SESSIONS.clear()
            cookie = "session=; Path=/; Max-Age=0"
        self.go("/", cookie)

    def go(self, path, cookie=None):
        cookies = [("Set-Cookie", cookie)] if cookie else []
        self.answer("", 303, [("Location", OWN + path), *cookies])

    def answer(self, content, status=200, headers=(), kind="text/html"):
        data = content.encode()
        if kind == "text/html":
            data = f"<!doctype html><title>Plans</title><body>{content}".encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
