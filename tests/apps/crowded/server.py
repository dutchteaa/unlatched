"""A made-up app with all its pages on one address, such as `/?page=tags`.

What makes it hard for an automatic browser: a menu on every page has the same words as the buttons
of the page itself, the button to log out is only in a menu, the link to one page is only made when
you open another menu, the calendar never ends, and you can only log in with an email address.

It has no bugs, and it can't save files. With OPEN=1 it can, and then it has a few bugs: visitors can
open the page with the tags, logging out only forgets the cookie, and `admin@example.com` still has
its first password.

With PLANS=shared or PLANS=leaky, everyone can make an account and has their own things. The plans are
only behind the closed menu. If they are shared, everyone sees all of them, on purpose. If they are
leaky, you only see your own ones, but you can open the plan of someone else by its number. There is
also a page for everyone, and visitors only find that in a closed menu on the login page.
"""

import html
import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlsplit

OPEN = os.environ.get("OPEN") == "1"
PLANS = os.environ.get("PLANS")
USERS = {"admin@example.com": "changeme" if OPEN else secrets.token_hex(16)}
SESSIONS = {}  # session -> email address
SAVED = {"notes": [], "tags": [], "rooms": [], "files": [], "plans": []}  # (who made it, name)
CONTENT = {}
WORDS = ("home", "files", "news", "help", "people", "calendar", "notes", "rooms", "tags")
FIRST = len(USERS)  # only the first visitor can make an account, unless there are plans

STYLE = "<style>.menu:not(.open) .items { display: none }</style>"
# The words of the open menu are inside the thing that you click on, as in many old menus.
MENU = """<div class=menu tabindex=0 role=menu aria-haspopup=true aria-label="{name}"
  onclick="this.classList.toggle('open')">{name}<div class=items>{items}</div></div>"""
APPS = """<button aria-haspopup=menu aria-label="Open the main menu"
  onclick="apps.innerHTML = {links}">::</button><nav id=apps></nav>"""
ADD = """<button onclick="dialog.innerHTML = {form}">Add</button>"""
FORM = """<div role=dialog><form method=post action='/save?{query}'><input name=name
  placeholder=Name><button>Save</button></form></div>"""
UPLOAD = """<form method=post action='/upload' enctype='multipart/form-data'>
  <input type=file name=file><button>Upload</button></form>"""


def apps_menu(links):
    return APPS.format(links=html.escape(json.dumps(links)))


ABOUT = "<a href=/about>About</a> " if PLANS else ""


def link(text, **query):
    return f"<a href='/?{html.escape(urlencode(query))}'>{html.escape(text)}</a> "


def can_sign_up():
    return bool(PLANS) or len(USERS) == FIRST


def add(kind):
    return ADD.format(form=html.escape(json.dumps(FORM.format(query=f"kind={kind}"))))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        url = urlsplit(self.path)
        query = {name: values[0] for name, values in parse_qs(url.query).items()}
        name = query.get("page", "home")
        if url.path == "/logout":
            if not OPEN:
                SESSIONS.pop(self.session(), None)
            self.answer(to="/", cookie="session=; Max-Age=0")
        elif url.path == "/signup" and can_sign_up():
            self.answer(self.account("Sign up"))
        elif PLANS and url.path == "/about":
            self.answer("<h1>About</h1><p>We made this for everyone who forgets things.</p>")
        elif url.path == "/login":
            self.answer(self.account("Log in"))
        elif OPEN and url.path == "/" and name == "tags":
            self.answer(self.page("tags", query))
        elif self.session() not in SESSIONS:
            self.answer(to="/login")
        elif url.path == "/" and name in (*WORDS, "plans"):
            self.answer(self.page(name, query))
        elif PLANS and url.path == "/" and name == "plan":
            self.answer(self.page(name, query))  # bug, unless they are shared: whose is it?
        elif url.path.removeprefix("/files/") in CONTENT:
            self.answer(CONTENT[url.path.removeprefix("/files/")], kind="application/octet-stream")
        else:
            self.answer("<h1>Not found</h1>", status=404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        url = urlsplit(self.path)
        if url.path in ("/login", "/signup"):
            form = {name: values[0] for name, values in parse_qs(body.decode()).items()}
            self.enter(url.path, form.get("email", ""), form.get("password", ""))
        elif self.session() not in SESSIONS:
            self.answer("<h1>Log in first</h1>", status=401)
        elif url.path == "/visits":
            self.answer("Not so fast", status=429)
        elif url.path == "/upload":
            self.upload(body)
        else:
            kind = parse_qs(url.query)["kind"][0]
            names = parse_qs(body.decode()).get("name", [])
            SAVED[kind] += [(SESSIONS[self.session()], name) for name in names]
            self.answer(to=f"/?page={kind}")

    def enter(self, path, email, password):
        if "@" not in email:
            self.answer(to=path)  # never looks at the password
        elif path == "/signup" and can_sign_up() and email not in USERS:
            USERS[email] = password
            self.let_in(email)
        elif path == "/login" and password and USERS.get(email) == password:
            self.let_in(email)
        else:
            self.answer(self.account("Log in", "Wrong email address or password"), status=401)

    def let_in(self, email):
        SESSIONS[new := secrets.token_hex(16)] = email
        self.answer(to="/", cookie=f"session={new}; HttpOnly")

    def upload(self, body):
        if not OPEN:
            self.answer("<h1>The disk is full</h1>", status=500)
            return
        name = body.partition(b'filename="')[2].partition(b'"')[0].decode()
        content = body.partition(b"\r\n\r\n")[2].rpartition(b"\r\n--")[0]
        if name:
            SAVED["files"].append((SESSIONS[self.session()], name))
            CONTENT[name] = content
        self.answer(to="/?page=files")

    def session(self):
        return self.headers.get("Cookie", "").partition("session=")[2].partition(";")[0]

    def account(self, what, message=""):
        path = "/signup" if what == "Sign up" else "/login"
        other = "<a href=/signup>Sign up</a>" if can_sign_up() and path == "/login" else ""
        # `novalidate`: the app itself has to say that this is no email address.
        return f"""<h1>{what}</h1><p>{message}</p><form method=post action={path} novalidate>
          <input type=email name=email placeholder=Email><input type=password name=password>
          <button>{what}</button></form>{other}{apps_menu(ABOUT) if PLANS else ""}"""

    def shown(self, kind):
        """Return the number and the name of the things that this person may see in a list."""
        me = SESSIONS.get(self.session())
        everyone = not PLANS or (PLANS == "shared" and kind == "plans")
        return [(n, text) for n, (who, text) in enumerate(SAVED[kind]) if everyone or who == me]

    def page(self, name, query):
        # Every link has a new code in it, as in an app that wants to stop the browser from
        # remembering pages.
        pages = "".join(link(word, page=word, rid=secrets.token_hex(4)) for word in WORDS)
        # This is on every page, and comes before the buttons of the page itself.
        new = MENU.format(name="Add", items=add("notes").replace(">Add<", ">New note<"))
        account = MENU.format(name="Account", items="<a href=/logout>Log out</a>")
        apps = apps_menu(link("Plans", page="plans") + ABOUT)
        body = f"<h1>{name}</h1>"
        if name in ("rooms", "tags") or (PLANS and name == "plans"):
            body += add(name)
        if name == "files":
            body += UPLOAD
            names = [html.escape(name) for _, name in self.shown("files")]
            body += "".join(f"<a href='/files/{name}'>{name}</a> " for name in names)
        elif name == "plans":
            body += "".join(link(text, page="plan", id=n) for n, text in self.shown(name))
        elif name == "plan":
            body += html.escape(SAVED["plans"][int(query["id"])][1])
        elif name in SAVED:
            body += "".join(f"<li>{html.escape(text)}</li>" for _, text in self.shown(name))
        if name == "calendar":
            month = int(query.get("month", "1")) + 1
            body += link("Next month", page=name, month=month)
            body += "".join(link(f"By {sort}", page=name, sort=sort) for sort in ("name", "date"))
        more = "<p>Everything that you have to remember, in one place.</p>" * 5
        # The app only wants to count a few visits, and that has nothing to do with the login.
        count = "<script>fetch('/visits', {method: 'POST', body: 'one more'})</script>"
        return f"{pages}{new}{account}{apps}{body}{more}<div id=dialog></div>{count}"

    def answer(self, page="", status=200, to=None, cookie=None, kind="text/html; charset=utf-8"):
        data = page if isinstance(page, bytes) else f"<title>Memo</title>{STYLE}{page}".encode()
        self.send_response(303 if to else status)
        for name, value in {"Location": to, "Set-Cookie": cookie}.items():
            if value:
                self.send_header(name, value)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
