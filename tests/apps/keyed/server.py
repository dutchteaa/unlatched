"""A notes app that works like many apps with a hosted database.

The page talks to the database itself, with a key that every visitor can read. So the database has
to decide who sees which rows. With LEAKY=1 it doesn't: anyone with the key gets all notes.
Otherwise it gives a stranger an empty list.
"""

import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KEY = "eyJhbGciOiJIUzI1NiJ9.eyJyb2xlIjoiYW5vbiJ9.cHVibGljLWtleS1mb3ItZXZlcnlvbmU"
LEAKY = os.environ.get("LEAKY") == "1"
USERS: dict[str, str] = {}
TOKENS: dict[str, str] = {}
NOTES: list[dict] = []

PAGE = """<!doctype html><meta charset="utf-8"><title>Notes</title><body><div id="app"></div>
<script>
const KEY = "__KEY__";
const app = document.getElementById("app"), token = localStorage.getItem("token");
const api = (path, opts = {}) => fetch(path, {...opts, headers: {apikey: KEY,
  Authorization: "Bearer " + (localStorage.getItem("token") || KEY),
  "Content-Type": "application/json"}});
function form(title, url) {
  app.innerHTML = `<h1>${title}</h1><form><label>Email <input type="email" name="email" required></label>
    <label>Password <input type="password" name="password" required></label>
    <button>${title}</button></form><p id="err"></p>`;
  app.querySelector("form").onsubmit = async (e) => {
    e.preventDefault();
    const r = await api(url, {method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(e.target)))});
    if (!r.ok) { document.getElementById("err").textContent = "Wrong email or password"; return; }
    localStorage.setItem("token", (await r.json()).access_token);
    location.href = "/";
  };
}
async function notes() {
  app.innerHTML = `<h1>My notes</h1><button id="out">Log out</button>
    <form><input name="text" placeholder="New note" required><button>Add note</button></form><ul></ul>`;
  document.getElementById("out").onclick = async () => {
    await api("/auth/v1/logout", {method: "POST"}); localStorage.removeItem("token"); location.href = "/";
  };
  app.querySelector("form").onsubmit = async (e) => {
    e.preventDefault();
    await api("/rest/v1/notes", {method: "POST", body: JSON.stringify(Object.fromEntries(new FormData(e.target)))});
    e.target.reset(); list();
  };
  list();
}
async function list() {
  const rows = await (await api("/rest/v1/notes?select=*")).json();
  app.querySelector("ul").replaceChildren(...rows.map(n => Object.assign(document.createElement("li"), {textContent: n.text})));
}
if (location.pathname === "/login") form("Log in", "/auth/v1/token");
else if (location.pathname === "/signup") form("Sign up", "/auth/v1/signup");
else if (token) notes();
else {
  app.innerHTML = `<h1>Welcome</h1><p>Keep your notes.</p><a href="/login">Log in</a> <a href="/signup">Sign up</a>`;
}
</script>"""


class Handler(BaseHTTPRequestHandler):
    def send(self, status, body, kind="application/json"):
        data = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def token(self):
        return self.headers.get("Authorization", "").removeprefix("Bearer ")

    def refused(self):
        """Refuse every request to the API without the public key."""
        if self.headers.get("apikey") == KEY:
            return False
        self.send(401, {"message": "No API key found in request"})
        return True

    def do_GET(self):
        if self.path.startswith("/rest/"):
            if not self.refused():
                if self.token() not in (KEY, "") and self.token() not in TOKENS:
                    return self.send(401, {"message": "bad token"})
                mine = TOKENS.get(self.token())
                self.send(200, [note for note in NOTES if LEAKY or note["owner"] == mine])
        elif self.path.split("?")[0] in ("/", "/login", "/signup"):
            self.send(200, PAGE.replace("__KEY__", KEY), "text/html; charset=utf-8")
        else:
            self.send(404, {"message": "not found"})

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.refused():
            return
        data = json.loads(body or b"{}")
        if self.path == "/auth/v1/logout":
            TOKENS.pop(self.token(), None)
            self.send(200, {})
        elif self.path in ("/auth/v1/token", "/auth/v1/signup"):
            email, password = data.get("email"), data.get("password")
            if self.path.endswith("signup") and email not in USERS:
                USERS[email] = password
            if USERS.get(email) != password:
                return self.send(400, {"message": "Invalid login credentials"})
            token = secrets.token_hex(24)
            TOKENS[token] = email
            self.send(200, {"access_token": token})
        elif self.path == "/rest/v1/notes" and self.token() in TOKENS:
            NOTES.append({"text": data.get("text"), "owner": TOKENS[self.token()]})
            self.send(201, {})
        else:
            self.send(401, {"message": "not allowed"})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8000), Handler).serve_forever()
