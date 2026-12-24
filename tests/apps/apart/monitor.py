"""Two other ports in the compose file that the pages of the app never use.

By default this runs as `monitor`: `/metrics` answers 200 with numbers in the Prometheus text
format, and everything else is 404. That is the mistake, because anyone can read the numbers.

With QUIET=1 this runs as `quiet`: every address, also `/metrics`, answers 200 with the same
plain text, including a line that starts with `# HELP requests`. That is no mistake and must
give no finding.
"""

import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = int(os.environ.get("PORT", "9090"))
QUIET = os.environ.get("QUIET") == "1"

METRICS = (
    "# HELP http_requests_total Total HTTP requests.\n"
    "# TYPE http_requests_total counter\n"
    "http_requests_total 42\n"
    "# HELP process_uptime_seconds Seconds since the server started.\n"
    "# TYPE process_uptime_seconds gauge\n"
    "process_uptime_seconds 120\n"
)

SAME_TEXT = (
    "This port answers every address with the same text.\n"
    "# HELP requests Total requests.\n"
    "requests 0\n"
)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = self.path.partition("?")[0]
        if QUIET:
            self.answer(SAME_TEXT)
        elif path == "/metrics":  # the bug: numbers for monitoring, open to anyone
            self.answer(METRICS)
        else:
            self.answer("not found\n", status=404)

    def answer(self, text, status=200):
        data = text.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


ThreadingHTTPServer(("", PORT), Handler).serve_forever()
