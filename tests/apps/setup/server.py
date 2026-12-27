"""An app without mistakes that needs a setup first.

The setup asks to choose a database, and its button only works after that. Then the app is gone for
a moment, because it starts again. After that, one form has both a button to log in and a button to
sign up.

With SECRET_FILE, it first asks for a secret that it saved in that file. This proves that you can look
inside the container, so a stranger can't do the setup before you.

With WAIT, the setup is one page that first shows a message, and only sends its form after that many
milliseconds. Then making everything takes a while.
"""

import os
import re
import secrets
import threading
import time
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

USERS, SESSIONS, LISTS = {}, {}, []
database = None
secret_file = Path(os.environ["SECRET_FILE"]) if "SECRET_FILE" in os.environ else None
secret = secrets.token_urlsafe(24) if secret_file else ""
locked = bool(secret)
WAIT = os.environ.get("WAIT")

LOCKED = """<h1>Welcome</h1><p>Look in the log to see where the secret is.</p>
<form method="post" action="/unlock">
<input type="password" name="secret" placeholder="Secret"><button>Continue</button></form>"""
SETUP = """<h1>Welcome</h1><p>Where should this app keep its data?</p>
<form method="post" action="/setup/database">
<input type="radio" id="small" value="file"><label for="small">One file</label>
<input type="radio" id="large" value="server"><label for="large">A server</label>
<button id="next" disabled>Next</button></form>
<script>
for (const choice of document.querySelectorAll("[type=radio]")) {
  choice.onchange = () => { next.disabled = false };
}
</script>"""
INSTALL = """<h1>Welcome</h1><main>
<input type="email" name="email" placeholder="Email">
<input type="password" name="password" placeholder="Password">
<button id="install" type="button">Install</button></main>
<script>
install.onclick = () => {
  const body = new URLSearchParams();
  for (const field of document.querySelectorAll("input")) body.set(field.name, field.value);
  document.querySelector("main").textContent = "One moment, please";
  setTimeout(async () => {
    await fetch("/install", {method: "POST", body});
    location = "/";
  }, WAIT);
};
</script>"""
WELCOME = """<form method="post" action="/login">
<input type="email" name="email" placeholder="Email">
<input type="password" name="password" placeholder="Password">
<button>Sign in</button> <button formaction="/register">Register</button></form>"""
HOME = """<form method="post" action="/lists"><input name="title" placeholder="Title">
<button>Add</button></form>{lists}
<form method="post" action="/logout"><button>Log out</button></form>"""


class Handler(BaseHTTPRequestHandler):
    def user(self):
        match = re.search(r"session=(\w+)", self.headers.get("Cookie", ""))
        return SESSIONS.get(match[1]) if match else None

    def do_GET(self):
        number = re.fullmatch(r"/lists/(\d+)", self.path)
        if locked:
            self.answer(LOCKED)
        elif WAIT and not database:
            self.answer(INSTALL.replace("WAIT", WAIT))
        elif self.path == "/setup/database" and not database:
            self.answer(SETUP)
        elif not database:
            self.go("/setup/database")
        elif self.path == "/" and not self.user():
            self.answer(WELCOME)
        elif self.path == "/":
            links = [f'<p><a href="/lists/{n}">{escape(t)}</a></p>' for n, t in enumerate(LISTS)]
            if secret:
                links.append(f'<p><a href="/ready/{secret}">Your app is ready</a></p>')
            self.answer(HOME.format(lists="".join(links)))
        elif not self.user():
            self.go("/")
        elif number and int(number[1]) < len(LISTS):
            self.answer(f"<h1>{escape(LISTS[int(number[1])])}</h1>")
        elif secret and self.path == f"/ready/{secret}":
            self.answer("<h1>What to do next</h1>")
        else:
            self.answer("Not found", 404)

    def do_POST(self):
        global database, locked
        form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length", 0))).decode())
        email, password = (form.get(name, [""])[0] for name in ("email", "password"))
        cookie = None
        if locked:
            if form.get("secret") != [secret]:
                self.answer(LOCKED, 403)
                return
            locked = False
            secret_file.unlink()  # it only works once
            self.go("/")
            return
        if self.path == "/setup/database" and not database:
            database = "file"
            self.answer("Making the database. This can take a moment.")
            # In another thread, because this waits until the answer is sent.
            threading.Thread(target=self.server.shutdown).start()
            return
        if self.path == "/install" and email and password and not database:
            time.sleep(4)
            USERS[email], database = password, "file"
            self.answer("Ready")
            return
        # Only the first visitor can make an account, and has to log in after that.
        if self.path == "/register" and email and password and not USERS:
            USERS[email] = password
        elif self.path == "/login" and password and USERS.get(email) == password:
            session = secrets.token_hex(16)
            SESSIONS[session] = email
            cookie = f"session={session}; Path=/; HttpOnly"
        elif self.path == "/lists" and self.user():
            LISTS.append(form.get("title", [""])[0])
        elif self.path == "/logout" and self.user():
            SESSIONS.clear()
            cookie = "session=; Path=/; Max-Age=0"
        self.go("/", cookie)

    def go(self, path, cookie=None):
        self.answer("", 303, [("Location", path), *([("Set-Cookie", cookie)] if cookie else [])])

    def answer(self, content, status=200, headers=()):
        data = f"<!doctype html><title>Lists</title>{content}".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)


if locked:
    secret_file.write_text(f"{secret}\n")
    print(f"To complete the setup, use the secret stored in {secret_file}.")

ThreadingHTTPServer.allow_reuse_address = True
while True:
    with ThreadingHTTPServer(("", 8000), Handler) as server:
        server.serve_forever()
    time.sleep(10)
