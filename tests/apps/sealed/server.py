import json
import os
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        host = self.headers.get("Host", "")
        if self.path == "/inside":
            self.redirect(f"https://{host}/login")
        elif self.path == "/elsewhere":
            self.redirect("https://live.example.com/login")
        elif self.path == "/name":  # an app can choose its certificate or its page by this
            self.answer(str(getattr(self.connection, "asked_for", None)))
        elif self.path == "/headers":
            self.answer(json.dumps(dict(self.headers.items())), "application/json")
        else:
            self.answer("hello from sealed")

    def redirect(self, target):
        self.send_response(302)
        self.send_header("Location", target)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def answer(self, content, kind="text/plain"):
        data = content.encode()
        self.send_response(200)
        self.send_header("Content-Type", f"{kind}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


if __name__ == "__main__":
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(HERE / "test-only-cert.pem", HERE / "test-only-key.pem")
    context.sni_callback = lambda connection, name, _: setattr(connection, "asked_for", name)
    port = int(os.environ.get("PORT", "8443"))
    server = ThreadingHTTPServer(("", port), Handler)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()
