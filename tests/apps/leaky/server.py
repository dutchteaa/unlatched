"""A small notes app, to test the checks. `leaky` and `tight` run this same file.

With LEAKY=1 it has one bug per check. Look for `LEAKY` to find them. Without it, the app does the
same things right, including some that look like a bug but are not.

Everyone has their own notes and files. With SHARED=1 all accounts see everything, on purpose, like
in a wiki. OPEN_SIGN_UP=1 lets more people make an account, which only the owner can do otherwise.
With TRUSTS_HEADER=1 it has one bug: it believes everyone who says who they are. HTTPS=1 is for an
app that only speaks HTTPS, and writes its full address in every link.
"""

import html
import json
import os
import re
import secrets
import ssl
import time
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote

LEAKY = os.environ.get("LEAKY") == "1"
SHARED = os.environ.get("SHARED") == "1"
OPEN_SIGN_UP = os.environ.get("OPEN_SIGN_UP") == "1"
TRUSTS_HEADER = os.environ.get("TRUSTS_HEADER") == "1"
HTTPS = os.environ.get("HTTPS") == "1"
USERS, SESSIONS = {}, {}
NOTES, FILES = {}, {}  # the owner comes first in every value
if LEAKY:  # bug: a login that everyone knows, and nobody has to change it
    USERS["admin"] = "admin"
READY = set()  # who finished the setup
JSON, TEXT = "application/json", "text/plain"

STATIC = {
    "app.css": ("text/css", "body { font-family: sans-serif }"),
    "app.js": ("text/javascript", "document.title += ' '"),
    "logo.svg": ("image/svg+xml", '<svg xmlns="http://www.w3.org/2000/svg" width="9" height="9"/>'),
}

# The time and the token change on every request, like in many real apps.
LOGIN = """<!doctype html><title>Notes</title><h1>Log in</h1>
<form method="post" action="/login"><input type="hidden" name="csrf" value="{token}">
<input type="hidden" name="next" value="{path}">
<label>Name <input name="name"></label> <label>Password <input name="password" type="password"></label>
<button>Log in</button></form>
<p><a href="/signup">Sign up</a> <a href="/about">About</a></p><footer>{now}</footer>"""

SIGNUP = """<!doctype html><title>Notes</title><h1>Sign up</h1>
<form method="post" action="/signup"><label>Name <input name="name" value="owner" required></label>
<label>Email <input name="email" type="email" required></label>
<label>Password <input name="password" type="password" required></label>
<label>Repeat password <input name="repeat" type="password" required></label>
<label><input name="terms" type="checkbox" required> I agree</label>
<button>Create account</button></form>
<script>
// Many apps send their forms like this, without loading a new page.
document.querySelector("form").onsubmit = async event => {
  event.preventDefault();
  await fetch("/signup", {method: "POST", body: new URLSearchParams(new FormData(event.target))});
  location = "/";
};
</script>"""

SETUP = """<!doctype html><title>Setup</title><h1>Almost done</h1>
<button type="button" onclick="extra.hidden = false">Create provider</button>
<p id="extra" hidden>You don't need this.</p>
<form method="post" action="/setup"><label>Title <input name="title"></label>
<button type="button" onclick="this.form.submit()">Next</button></form>"""

# This writes about numbers for a monitoring tool, but it doesn't have any. And it has a picture from
# another server, but doesn't let the browser load it.
ABOUT = """<!doctype html><title>Notes</title>
<meta http-equiv="Content-Security-Policy" content="img-src 'self'">
<img src="https://blocked.example.com/x.png" alt=""><h1>About</h1><p>A small notes app. Its numbers look like
this:</p><pre>
# HELP notes_total All notes.
notes_total 0
</pre>"""

# Like many apps, an open page keeps asking for news.
PAGE = """<!doctype html><title>Notes</title><link rel="stylesheet" href="/static/app.css">
<script src="/static/app.js" defer></script><img src="/static/logo.svg" alt="">
<nav><a href="/">Home</a> <a href="/notes">Notes</a> <a href="/files">Files</a>
<a href="/settings">Settings</a> <a href="/about">About</a> <a href="/logout">Log out</a></nav>
{body}<footer>{now}</footer>
<script>setInterval(() => fetch("/api/notes"), 1000)</script>"""

NOTES_PAGE = """<h1>Notes</h1><ul id="list"></ul>
<form method="post" action="/notes"><input name="text" placeholder="New note"> <button>Add</button></form>
<script>
// "Do you want to leave this page?"
window.onbeforeunload = event => event.preventDefault();
fetch("/api/notes").then(r => r.json()).then(notes => {
  for (const [number, text] of notes) {
    const link = document.createElement("a");
    link.href = "/notes/" + number; link.textContent = text;
    const item = document.createElement("li"); item.append(link); list.append(item);
  }
})</script>"""

FILES_PAGE = """<h1>Files</h1><ul>{links}</ul>
<form method="post" action="/files" enctype="multipart/form-data">
<input name="file" type="file" required> <button>Upload</button></form>"""

SETTINGS_PAGE = """<h1>Settings</h1><pre id="out"></pre>
<script>fetch("/api/settings").then(r => r.text()).then(text => { out.textContent = text })</script>
<button>Delete my account</button>"""


class Handler(BaseHTTPRequestHandler):
    def session(self):
        match = re.search(r"session=(\w+)", self.headers.get("Cookie", ""))
        return match[1] if match else None

    def user(self):
        name = self.headers.get("Remote-User")
        if TRUSTS_HEADER and name in USERS:  # bug: this can come from anyone, not only a proxy
            return name
        return SESSIONS.get(self.session())

    def mine(self, things):
        """Return the notes or files that this visitor may see."""
        return {k: v for k, v in things.items() if SHARED or v[0] == self.user()}

    def do_GET(self):
        path = self.path.partition("?")[0]
        folder, _, name = path.rpartition("/")
        name = unquote(name)
        # These are public on purpose.
        if path == "/about":
            self.answer(ABOUT)
        elif path == "/signup":
            self.answer(SIGNUP)
        elif folder == "/static" and name in STATIC:
            # Files that came with the app have an old date. Only logged-in pages load these.
            kind, text = STATIC[name]
            self.answer(text, kind=kind, modified=os.path.getmtime(os.__file__))
        elif path == "/metrics" and LEAKY:  # bug: numbers for a monitoring tool, open to anyone
            self.answer(f"# HELP notes_total All notes.\nnotes_total {len(NOTES)}\n", kind=TEXT)
        elif path == "/.git/config" and LEAKY:  # bug: the source code was copied with its history
            self.answer("[core]\n\trepositoryformatversion = 0\n", kind=TEXT)
        elif path == "/static/" and LEAKY:  # bug: a folder listing
            self.listing(path, STATIC)
        elif path == "/files/" and LEAKY:  # bug: a folder listing with private files
            self.listing(path, FILES)
        elif path == "/api/notes" and LEAKY:  # bug: the page checks the login, the API does not
            notes = self.mine(NOTES) if self.user() else NOTES
            self.answer(json.dumps([(n, text) for n, (_, text) in notes.items()]), kind=JSON)
        elif path == "/api/settings" and LEAKY:  # bug: the same, but without our own text in it
            self.answer('{"theme": "dark", "limit": 5}', kind=JSON)
        elif folder == "/files" and name in FILES and LEAKY:  # bug: anyone can open an upload
            self.file(name)
        elif path == "/logout":
            if not LEAKY:  # bug: only the browser forgets the session
                SESSIONS.pop(self.session(), None)
            self.redirect("/", cookie="session=; Path=/; Max-Age=0")
        elif not self.user():
            # The same page for everything, also for paths that don't exist, and always with 200.
            page = LOGIN.format(
                token=secrets.token_hex(8), path=html.escape(self.path), now=time.time()
            )
            if name := self.headers.get("Remote-User"):
                page += f"<p>Welcome back, {html.escape(name)}!</p>"  # you still have to log in
            self.answer(page)
        elif path == "/setup":
            self.answer(SETUP)
        elif path == "/" and self.user() not in READY:
            self.redirect("/setup")
        elif path == "/notes":
            self.page(NOTES_PAGE)
        elif path == "/api/notes":
            notes = self.mine(NOTES).items()
            self.answer(json.dumps([(n, text) for n, (_, text) in notes]), kind=JSON)
        elif folder == "/notes" and name in (NOTES if LEAKY else self.mine(NOTES)):
            # bug: it asks for a login, but not whose note this is
            self.page(f"<h1>Note</h1><p>{html.escape(NOTES[name][1])}</p>")
        elif path == "/files":
            links = "".join(
                f'<li><a href="/files/{quote(n)}">{html.escape(original)}</a></li>'
                for n, (_, original, _) in self.mine(FILES).items()
            )
            self.page(FILES_PAGE.format(links=links))
        elif folder == "/files" and name in self.mine(FILES):
            self.file(name)
        elif folder in ("/notes", "/files"):
            # The address can have our test text in it, and repeating that is not a leak.
            self.page(f"<h1>Not found</h1><p>{html.escape(name)}</p>", status=404)
        elif path == "/settings":
            self.page(SETTINGS_PAGE)
        elif path == "/api/settings":
            self.answer('{"theme": "dark", "limit": 5}', kind=JSON)
        else:
            self.page(f"<h1>Welcome {html.escape(self.user())}</h1>")

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path == "/files":
            if self.user():
                head, _, content = body.partition(b"\r\n\r\n")
                original = re.search(r'filename="([^"]*)"', head.decode())[1]
                # The app picks its own name, so the canary is not in the address.
                stored = secrets.token_hex(6) + os.path.splitext(original)[1]
                FILES[stored] = (self.user(), original, content[: content.rindex(b"\r\n--")])
            self.redirect("/files")
            return
        form = {name: values[0] for name, values in parse_qs(body.decode()).items()}
        name, password = form.get("name", ""), form.get("password", "")
        if self.path == "/notes":
            if self.user() and form.get("text"):
                NOTES[str(len(NOTES) + 1)] = (self.user(), form["text"])
            self.redirect("/notes")
        elif self.path == "/signup":
            if USERS and not LEAKY and not OPEN_SIGN_UP:  # bug: not only the owner can sign up
                self.answer(SIGNUP + "<p>This app already has an owner.</p>")
                return
            if form.get("password") != form.get("repeat") or "terms" not in form or name in USERS:
                self.answer(SIGNUP + "<p>Please check the form.</p>")
                return
            time.sleep(0.5)  # hashing a password properly takes a moment
            USERS[name] = password
            self.redirect("/")  # you still have to log in
        elif self.path == "/setup":
            READY.add(self.user())
            self.redirect("/")
        elif self.path == "/login" and password and USERS.get(name) == password:
            self.log_in(name)
        else:
            self.redirect("/")

    def log_in(self, name):
        session = secrets.token_hex(16)
        SESSIONS[session] = name
        self.redirect("/", cookie=f"session={session}; Path=/; HttpOnly")

    def file(self, name):
        kind = "image/png" if name.endswith(".png") else TEXT
        self.answer(FILES[name][2], kind=kind, modified=time.time())

    def listing(self, path, names):
        links = "".join(f'<a href="{quote(name)}">{html.escape(name)}</a>\n' for name in names)
        self.answer(f"<title>Index of {path}</title><h1>Index of {path}</h1><pre>{links}</pre>")

    def page(self, body, status=200):
        self.answer(PAGE.format(body=body, now=time.time()), status=status)

    def redirect(self, target, cookie=None):
        self.send_response(303)
        if cookie:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def answer(self, content, kind="text/html; charset=utf-8", modified=None, status=200):
        if HTTPS and isinstance(content, str):
            here = f"https://{self.headers['Host']}/"
            content = content.replace('<a href="/', f'<a href="{here}')
            content = content.replace('action="/', f'action="{here}')
        data = content if isinstance(content, bytes) else content.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        # Many apps send this, also the ones that only speak plain HTTP.
        self.send_header("Content-Security-Policy", "upgrade-insecure-requests")
        self.send_header("Content-Length", str(len(data)))
        if modified:
            self.send_header("Last-Modified", formatdate(modified, usegmt=True))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


server = ThreadingHTTPServer(("", 8443 if HTTPS else 8000), Handler)
if HTTPS:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/srv/test-only-cert.pem", "/srv/test-only-key.pem")
    server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
