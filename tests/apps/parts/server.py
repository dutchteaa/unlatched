"""An app without mistakes that is made of web components, so all its words are in shadow roots.

Its setup starts with a page that has only buttons, and none of them sends a form. One of those puts
back the data of an earlier app, and then nobody can make an account anymore. The app has a button to
delete the account right next to the others.
"""

import json
import re
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

USERS, SESSIONS, ITEMS = {}, {}, []

PAGE = """<!doctype html><title>Shelf</title><x-app></x-app>
<script>
const part = (name, html, ready = () => {}) => customElements.define(name, class extends HTMLElement {
  constructor() { super(); this.attachShadow({mode: "open"}).innerHTML = html }
  connectedCallback() { ready(this, this.shadowRoot) }
});
part("x-button", "<button type=button><slot></slot></button>");
part("x-field", "<label></label> <input>", (host, root) => {
  const input = root.querySelector("input");
  root.querySelector("label").textContent = host.getAttribute("label");
  input.type = host.getAttribute("type") || "text";
  input.name = host.getAttribute("name");
});
const post = (path, data = {}) => fetch(path, {method: "POST", body: JSON.stringify(data)});
const PAGES = {
  start: `<h1>Welcome to your shelf</h1><p>What do you want to do?</p>
    <x-button go="/api/import">Import my old shelf</x-button>
    <x-button show="account">Create my shelf</x-button>`,
  account: `<h1>Who are you?</h1><x-field name="name" label="Name"></x-field>
    <x-field name="password" type="password" label="Password"></x-field>
    <x-button go="/api/setup">Create account</x-button>`,
  login: `<h1>Shelf</h1><x-field name="name" label="Name"></x-field>
    <x-field name="password" type="password" label="Password"></x-field>
    <x-button go="/api/login">Log in</x-button>`,
  home: `<h1>My shelf</h1><x-button go="/api/logout">Log out</x-button>
    <x-button go="/api/forget">Delete account</x-button>
    <section><x-field name="title" label="Title"></x-field>
    <x-button go="/api/items">Add</x-button></section><ul></ul>`,
};
part("x-app", "", async (host, root) => {
  const show = page => {
    root.innerHTML = PAGES[page];
    for (const button of root.querySelectorAll("x-button")) button.onclick = async () => {
      if (button.hasAttribute("show")) return show(button.getAttribute("show"));
      const fields = [...root.querySelectorAll("x-field")].map(
        field => [field.getAttribute("name"), field.shadowRoot.querySelector("input").value]);
      await post(button.getAttribute("go"), Object.fromEntries(fields));
      location.href = "/";
    };
  };
  if (location.pathname === "/onboarding") return show("start");
  const answer = await fetch("/api/items");
  show(answer.ok ? "home" : "login");
  if (answer.ok) for (const title of await answer.json()) {
    const item = document.createElement("li"); item.textContent = title;
    root.querySelector("ul").append(item);
  }
});
</script>"""


class Handler(BaseHTTPRequestHandler):
    def session(self):
        match = re.search(r"session=(\w+)", self.headers.get("Cookie", ""))
        return match[1] if match else None

    def do_GET(self):
        if self.path == "/api/items":
            known = self.session() in SESSIONS
            self.answer(json.dumps(ITEMS) if known else "log in first", 200 if known else 401)
        elif not USERS and self.path != "/onboarding":
            self.answer("", 302, to="/onboarding")
        elif USERS and self.path == "/onboarding":
            self.answer("", 302, to="/")
        else:
            self.answer(PAGE, kind="text/html")

    def do_POST(self):
        form = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        cookie, name, password = None, form.get("name"), form.get("password")
        if self.path == "/api/import" and not USERS:
            USERS["someone"] = secrets.token_hex(16)
        elif self.path == "/api/setup" and not USERS and name and password:
            USERS[name] = password
        if self.path in ("/api/setup", "/api/login"):
            if password and USERS.get(name) == password:
                session = secrets.token_hex(16)
                SESSIONS[session] = name
                cookie = f"session={session}; Path=/; HttpOnly"
        elif self.session() in SESSIONS:
            if self.path == "/api/items":
                ITEMS.append(form["title"])
            elif self.path == "/api/logout":
                del SESSIONS[self.session()]
            elif self.path == "/api/forget":
                USERS[SESSIONS[self.session()]] = secrets.token_hex(16)
                SESSIONS.clear()
                ITEMS.clear()
        self.answer("ok", cookie=cookie)

    def answer(self, content, status=200, kind="text/plain", cookie=None, to=None):
        data = content.encode()
        self.send_response(status)
        for name, value in {"Set-Cookie": cookie, "Location": to}.items():
            if value:
                self.send_header(name, value)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
