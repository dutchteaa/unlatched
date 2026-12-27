"""An app without mistakes that already has an account, and that hides if you are logged in.

Everyone knows its first login, admin / admin. So it shows nothing until that has a new password,
and then asks to log in again. Its start page is the same for everyone, also after logging in. The
page after that has a password field too, but not for logging in. Only someone who used a wrong
password sees the page about that, and it doesn't mean that they got in.

With HOUSE=page or HOUSE=dialog, the first login ends with something to read and a box to tick. You
are only in after that, and whoever opens another page first has to log in again. The box on the page
is readonly, which does nothing for a checkbox, and invisible below a drawing. In the dialog, the
box is no real checkbox, the login form is still behind it, and the right login gets a 403.

With CLOSED=401, a visitor gets the login page on every address, with that status. With NAME, the app
only wants to be opened by that name, and gives an error for every other one.
"""

import os
import re
import secrets
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

FIRST = "admin"
HOUSE, NAME = os.environ.get("HOUSE"), os.environ.get("NAME")
CLOSED = int(os.environ.get("CLOSED", 0))
SESSIONS, ROOMS, TICKETS = set(), [], set()
password, has_read = FIRST, not HOUSE

LOBBY = """<h1>Rooms</h1><p>Who sits where?</p><a href="/desk">Sign in</a>"""
SORRY = """<p>That did not work.</p><a href="/login">Log in again</a>"""
LOGIN = """<form method="post" action="/login">
<input name="username" placeholder="Name">
<input type="password" name="password" placeholder="Password"><button>Sign in</button></form>"""
RULES = """<h1>One more thing</h1><p>The last one here turns off the lights. The coffee is for
everyone, but the cake is not. Put the chairs back where they were, and be kind to the plants. Rooms
on the first floor are for four people at most. If you hear the bell, go outside and wait there.</p>
<label id="read"><input type="checkbox" id="box" readonly style="opacity: 0"> I have seen this</label> <a href="/">Map</a>
<button type="button" id="leave">I would rather leave</button>
<button type="button" id="enter" disabled>Open the door</button>"""
HOUSE_PAGE = (
    RULES
    + """<script>
box.onchange = () => { enter.disabled = !box.checked };
leave.onclick = () => { location = "/" };
enter.onclick = async () => { await fetch("/house", {method: "POST", body: "TICKET"});
  location = "/desk" };
</script>"""
)
HOUSE_DIALOG = """<div id="place"></div><script>
const form = document.querySelector("form");
form.onsubmit = async event => {
  event.preventDefault();
  const answer = await fetch("/login", {method: "POST", body: new URLSearchParams(new FormData(form))});
  const ticket = answer.headers.get("X-Ticket");
  if (!ticket) { location = answer.url; return }
  place.innerHTML = `<div role="dialog">${RULES}</div>`;
  read.innerHTML = '<button type="button" role="checkbox" aria-checked="false" id="box"></button>'
    + '<span>I have seen this</span>';
  box.onclick = () => { box.setAttribute("aria-checked", "true"); enter.disabled = false };
  leave.onclick = () => { location = "/" };
  enter.onclick = async () => { await fetch("/house", {method: "POST", body: ticket});
    location = "/desk" };
};
</script>""".replace("${RULES}", RULES)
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
        if NAME and self.headers.get("Host") != NAME:
            print(f"Refused {self.headers.get('Host')}: only {NAME} is allowed", flush=True)
            self.answer("<h1>Bad request</h1>", 400)
        elif CLOSED and not self.known():
            self.answer(LOGIN, CLOSED)
        elif CLOSED and self.path == "/":
            self.go("/desk")
        elif self.path == "/":
            self.answer(LOBBY)
        elif self.path == "/sorry" and "wrong=1" in self.headers.get("Cookie", ""):
            self.answer(SORRY)
        elif not self.known():
            login = LOGIN + (HOUSE_DIALOG if HOUSE == "dialog" else "")
            self.answer(login) if self.path == "/login" else self.go("/login")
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
        global password, has_read
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        form = parse_qs(body)
        value = {name: values[0] for name, values in form.items()}
        cookie = None
        if self.path == "/login":
            if value.get("username") != "admin" or value.get("password") != password:
                self.go("/sorry", "wrong=1; Path=/; HttpOnly")
                return
            if not has_read:
                TICKETS.add(ticket := secrets.token_hex(16))
                page = HOUSE_PAGE.replace("TICKET", ticket) if HOUSE == "page" else ""
                status = 200 if HOUSE == "page" else 403
                self.answer(page, status, headers=[("X-Ticket", ticket)])
                return
            cookie = self.let_in()
        elif self.path == "/house" and body in TICKETS:
            has_read = True
            cookie = self.let_in()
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

    def let_in(self):
        session = secrets.token_hex(16)
        SESSIONS.add(session)
        return f"session={session}; Path=/; HttpOnly"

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
