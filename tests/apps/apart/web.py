"""An app in two parts. This one only has the page, which gets everything from `api.py`.

The address of the other part is only in the script, so nothing in the compose file or on the start
page tells that there is one.
"""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PAGE = (
    """<!doctype html><title>Recipes</title><div id="main"></div><script src="/app.js"></script>"""
)
SCRIPT = """
const API = "http://localhost:8000";
const ask = (path, options = {}) => fetch(API + path, {credentials: "include", ...options});
const send = (path, data) => ask(path, {
  method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(data),
});

function welcome() {
  main.innerHTML = `<form id="form"><input name="username" placeholder="Username">
    <input type="password" name="password" placeholder="Password">
    <button value="/login">Sign in</button> <button value="/register">Register</button></form>`;
  form.onsubmit = async event => {
    event.preventDefault();
    const data = {username: form.username.value, password: form.password.value};
    await send(event.submitter.value, data);
    location.reload();
  };
}

async function home() {
  main.innerHTML = `<form id="form"><input name="title" placeholder="Title">
    <button>Add</button></form><ul id="list"></ul><button id="out">Log out</button>`;
  form.onsubmit = async event => {
    event.preventDefault();
    await send("/recipes", {title: form.title.value});
    location.reload();
  };
  out.onclick = async () => { await send("/logout", {}); location.reload() };
  for (const id of await (await ask("/recipes")).json()) {
    const recipe = await (await ask("/recipes/" + id)).json();
    const link = document.createElement("a");
    link.href = API + "/print/" + id; link.textContent = recipe.title; list.append(link);
  }
}

ask("/me").then(answer => answer.ok ? home() : welcome());
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        script = self.path == "/app.js"
        data = (SCRIPT if script else PAGE).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/javascript" if script else "text/html")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("", 8000), Handler).serve_forever()
