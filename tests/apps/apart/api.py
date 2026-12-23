"""The other part of the app, on its own port. It only answers pages from `http://localhost:3000`.

It starts a little later than the page, and it has one bug: anyone can open the page to print.
"""

import json
import re
import secrets
import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGES = "http://localhost:3000"
USERS, SESSIONS, RECIPES = {}, set(), []


class Handler(BaseHTTPRequestHandler):
    def logged_in(self):
        match = re.search(r"session=(\w+)", self.headers.get("Cookie", ""))
        return bool(match) and match[1] in SESSIONS

    def do_OPTIONS(self):
        self.answer("")

    def do_GET(self):
        number = re.fullmatch(r"/(recipes|print)/(\d+)", self.path)
        known = number and int(number[2]) < len(RECIPES)
        if known and number[1] == "print":
            title = escape(RECIPES[int(number[2])])  # the bug: it doesn't ask who you are
            self.answer(f"<h1>{title}</h1>", kind="text/html")
        elif not self.logged_in():
            self.answer({"error": "log in first"}, 401)
        elif self.path == "/me":
            self.answer({"name": "you"})
        elif self.path == "/recipes":
            self.answer(list(range(len(RECIPES))))
        elif known:
            self.answer({"title": RECIPES[int(number[2])]})
        else:
            self.answer({"error": "not found"}, 404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.headers.get("Origin") != PAGES:
            self.answer({"error": "wrong page"}, 403)
            return
        form = json.loads(body)
        name, password = form.get("username"), form.get("password")
        cookie = None
        # Only the first visitor can make an account.
        if self.path == "/register" and name and password and not USERS:
            USERS[name] = password
        if self.path in ("/register", "/login") and password and USERS.get(name) == password:
            session = secrets.token_hex(16)
            SESSIONS.add(session)
            cookie = f"session={session}; Path=/; HttpOnly"
        elif self.path == "/recipes" and self.logged_in() and form["title"]:
            RECIPES.append(form["title"])
        elif self.path == "/logout" and self.logged_in():
            SESSIONS.clear()
            cookie = "session=; Path=/; Max-Age=0"
        self.answer({}, cookie=cookie)

    def answer(self, content, status=200, kind="application/json", cookie=None):
        data = (content if isinstance(content, str) else json.dumps(content)).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", PAGES)
        self.send_header("Access-Control-Allow-Credentials", "true")
        self.send_header("Access-Control-Allow-Headers", "content-type")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(data)


time.sleep(5)
ThreadingHTTPServer(("", 8000), Handler).serve_forever()
