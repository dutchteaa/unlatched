"""An app without mistakes that already has an account, and that hides if you are logged in.

Everyone knows its first login, admin / admin. So it shows nothing until that has a new password,
and then asks to log in again. Its start page is the same for everyone, also after logging in. The
page after that has a password field too, but not for logging in. Only someone who used a wrong
password sees the page about that, and it doesn't mean that they got in.
"""

import re
import secrets
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

FIRST = "admin"
SESSIONS, ROOMS = set(), []
password = FIRST

LOBBY = """<h1>Rooms</h1><p>Who sits where?</p><a href="/desk">Sign in</a>"""
SORRY = """<p>That did not work.</p><a href="/login">Log in again</a>"""
LOGIN = """<form method="post" action="/login">
<input name="username" placeholder="Name">
<input type="password" name="password" placeholder="Password"><button>Sign in</button></form>"""
NEW_PASSWORD = """<h1>Choose a new password first</h1><form method="post" action="/password">
<label>Current password <input type="password" name="current"></label>
<label>New password <input type="password" name="new"></label>
<label>New password again <input type="password" name="again"></label>
<button>Change password</button></form>"""
DESK = """<form method="post" action="/rooms"><input name="title" placeholder="Title">
<button>Add</button></form>{rooms}
<form method="post" action="/email"><p>Add your email address, if you like.</p>
<input type="email" name="email" placeholder="Email">
<input type="password" name="current" placeholder="Current password"><button>Save</button></form>
<form method="post" action="/logout"><button>Log out</button></form>"""


class Handler(BaseHTTPRequestHandler):
    def known(self):
        match = re.search(r"session=(\w+)", self.headers.get("Cookie", ""))
        return bool(match) and match[1] in SESSIONS

    def do_GET(self):
        number = re.fullmatch(r"/rooms/(\d+)", self.path)
        if self.path == "/":
            self.answer(LOBBY)
        elif self.path == "/sorry" and "wrong=1" in self.headers.get("Cookie", ""):
            self.answer(SORRY)
        elif not self.known():
            self.answer(LOGIN) if self.path == "/login" else self.go("/login")
        elif password == FIRST:
            self.answer(NEW_PASSWORD) if self.path == "/password" else self.go("/password")
        elif self.path == "/desk":
            links = [f'<p><a href="/rooms/{n}">{escape(t)}</a></p>' for n, t in enumerate(ROOMS)]
            self.answer(DESK.format(rooms="".join(links)))
        elif number and int(number[1]) < len(ROOMS):
            self.answer(f"<h1>{escape(ROOMS[int(number[1])])}</h1>")
        else:
            self.answer("Not found", 404)

    def do_POST(self):
        global password
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        value = {name: values[0] for name, values in form.items()}
        cookie = None
        if self.path == "/login":
            if value.get("username") != "admin" or value.get("password") != password:
                self.go("/sorry", "wrong=1; Path=/; HttpOnly")
                return
            session = secrets.token_hex(16)
            SESSIONS.add(session)
            cookie = f"session={session}; Path=/; HttpOnly"
        elif not self.known():
            pass
        elif self.path == "/password" and value.get("current") == password:
            if value.get("new") == value.get("again") and value.get("new") not in (None, FIRST):
                password = value["new"]
                SESSIONS.clear()
        elif self.path == "/rooms" and password != FIRST:
            ROOMS.append(value.get("title", ""))
        elif self.path == "/logout":
            SESSIONS.clear()
        self.go("/desk", cookie)

    def go(self, path, cookie=None):
        self.answer("", 303, [("Location", path), *([("Set-Cookie", cookie)] if cookie else [])])

    def answer(self, content, status=200, headers=()):
        data = f"<!doctype html><title>Rooms</title>{content}".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
