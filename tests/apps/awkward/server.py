"""An app without mistakes that is hard to use for an automatic browser.

Everything happens in one page. It has an unreachable skip link, a login form behind a button, a
hidden button to log out that is always there, a sign-up form behind another button, a button that
is only enabled after leaving a field, icons with their name as text, a dialog that is not a form, a
menu that covers another one, a menu with only your name on it and a file field without a form. The
page asks for https://, and your name comes after a redirect.
"""

import json
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote

USERS, SESSIONS, BOXES, FILES = {}, {}, [], {}

PAGE = """<!doctype html><title>Boxes</title>
<meta http-equiv="Content-Security-Policy" content="upgrade-insecure-requests">
<style>.skip { position: absolute; top: -99px } .cover { position: fixed; inset: 0; background: #eee }</style>
<a class="skip" href="#main">Skip to content</a><div id="main"></div>
<div hidden><button>Log out</button></div>
<script>
const show = html => { main.innerHTML = html };
const on = (id, action) => { document.getElementById(id).onclick = action };
const post = (path, data) => fetch(path, {method: "POST", body: JSON.stringify(data)});

function welcome() {
  show(`<p>Keep your things in boxes.</p><button id="enter">Log in</button>`);
  on("enter", logIn);
}

function logIn() {
  show(`<form id="form"><input name="name" placeholder="Name">
    <input name="password" type="password" placeholder="Password"><button>Log in</button></form>
    <button id="other">Register</button>`);
  form.onsubmit = async event => {
    event.preventDefault();
    await post("/api/login", {name: form.name.value, password: form.password.value});
    location.reload();
  };
  on("other", register);
}

function register() {
  show(`<form id="form"><input name="user" placeholder="Name">
    <input name="password" type="password" placeholder="Password">
    <button type="button" id="eye" aria-label="Confirm password visible">o</button></form>
    <button id="send" disabled>Create account</button>`);
  form.password.onchange = () => { send.disabled = false };
  on("eye", () => { form.password.type = "text" });
  on("send", async () => {
    await post("/api/register", {name: form.user.value, password: form.password.value});
    location.reload();
  });
}

async function home() {
  show(`<button id="now" aria-haspopup="true">Now open</button>
    <button id="who"></button>
    <input placeholder="Search..."> <button id="nothing">Upload</button>
    <button id="add" title="New box"><i>create_new_box</i></button>
    <input type="file" id="file" hidden><ul id="list"></ul><div id="extra"></div>`);
  on("now", () => { extra.innerHTML = '<div class="cover">Nothing is open</div>' });
  who.textContent = await (await fetch("/api/name")).text();
  on("who", () => {
    extra.innerHTML = '<button id="out"><i>exit_to_app</i>Log out</button>';
    on("out", async () => { await post("/api/logout", {}); location.reload() });
  });
  on("add", () => {
    extra.innerHTML = '<input id="title" placeholder="Name"><button id="make">Create</button>';
    on("make", async () => { await post("/api/boxes", {name: title.value}); location.reload() });
  });
  document.onkeydown = event => { if (event.key === "Escape") extra.innerHTML = "" };
  file.onchange = async () => {
    await fetch("/api/files/" + file.files[0].name, {method: "POST", body: file.files[0]});
    location.reload();
  };
  for (const box of await (await fetch("/api/boxes")).json()) {
    const item = document.createElement("li"); item.textContent = box; list.append(item);
  }
  for (const name of await (await fetch("/api/files")).json()) {
    const link = document.createElement("a");
    link.href = "/api/files/" + name; link.textContent = name; list.append(link);
  }
}

fetch("/api/me").then(answer => answer.ok ? home() : welcome());
</script>"""


class Handler(BaseHTTPRequestHandler):
    def session(self):
        match = re.search(r"session=(\w+)", self.headers.get("Cookie", ""))
        return match[1] if match else None

    def do_GET(self):
        name = unquote(self.path.removeprefix("/api/files/"))
        if not self.path.startswith("/api/"):
            self.answer(PAGE, kind="text/html")
        elif self.session() not in SESSIONS:
            self.answer("log in first", 401)
        elif self.path == "/api/name":
            self.answer("", 302, to="/api/me")
        elif self.path == "/api/me":
            self.answer(SESSIONS[self.session()])
        elif self.path == "/api/boxes":
            self.answer(json.dumps(BOXES))
        elif self.path == "/api/files":
            self.answer(json.dumps(list(FILES)))
        elif name in FILES:
            self.answer(FILES[name])
        else:
            self.answer("not found", 404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        known = self.session() in SESSIONS
        cookie = None
        if self.path.startswith("/api/files/"):
            if known:
                FILES[unquote(self.path.removeprefix("/api/files/"))] = body
        elif self.path == "/api/boxes" and known:
            BOXES.append(json.loads(body)["name"])
        elif self.path == "/api/logout":
            SESSIONS.pop(self.session(), None)
            cookie = "session=; Path=/; Max-Age=0"
        elif self.path in ("/api/login", "/api/register"):
            form = json.loads(body)
            # Only the first visitor can make an account.
            if self.path == "/api/register" and form["name"] and form["password"] and not USERS:
                USERS[form["name"]] = form["password"]
            if form["password"] and USERS.get(form["name"]) == form["password"]:
                session = secrets.token_hex(16)
                SESSIONS[session] = form["name"]
                cookie = f"session={session}; Path=/; HttpOnly"
        self.answer("ok", cookie=cookie)

    def answer(self, content, status=200, kind="text/plain", cookie=None, to=None):
        data = content if isinstance(content, bytes) else content.encode()
        self.send_response(status)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if to:
            self.send_header("Location", to)
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
