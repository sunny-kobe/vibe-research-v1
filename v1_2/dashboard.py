"""Serve only the dashboard and its public market reports on loopback."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
AUDIT_PATH = re.compile(r"/outputs/v1_1/runs/[A-Za-z0-9_-]+/(?:summary\.json|"
                        r"backtests/matrix\.json|shadow/shadow-report\.json|risk/reference-risk\.json)")
FILES = {"/v1_1/dashboard.html", "/outputs/v1_1/latest.json", "/outputs/v1_2/latest.json"}


class Dashboard(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/v1_1/dashboard.html")
            self.end_headers()
            return
        if path not in FILES and not AUDIT_PATH.fullmatch(path):
            self.send_error(404)
            return
        try:
            file = (self.server.report_root / path.lstrip("/")).resolve()
            if not file.is_relative_to(self.server.report_root):
                self.send_error(404)
                return
            body = file.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8" if path.endswith(".html") else "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


def server(port, root=ROOT):
    http = ThreadingHTTPServer(("127.0.0.1", port), Dashboard)
    http.report_root = root.resolve()
    return http


if __name__ == "__main__":
    with server(5932) as http:
        http.serve_forever()
