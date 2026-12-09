"""A local HTTPS server that stands in for a source's website during an eval.

It answers from a routes table (URL path -> Response) and logs every request so graders can check what the agent
fetched. It speaks HTTPS because WebFetch always upgrades to it; the certificate is self-signed for 127.0.0.1 and
made fresh in a temp dir each time, and the agent is told to trust it (see SourcingEnv.ca_cert).

    routes = routes_from_manifest(FIXTURES_DIR / "maine_legislature")
    with FixtureServer(routes) as server:
        server.url("/ofpr/total-state-budget-information/9304")  # https://127.0.0.1:<port>/ofpr/...
        ...
        server.requests  # [Request(method="GET", path="/doc/12522", status=200), ...]
        server.errors    # connections that failed before a request, e.g. a client that didn't trust the cert
"""
import sys
import http.server
import json
import ssl
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from evals.sourcing.pdfs import make_budget_pdf, make_cover_pdf

HOST = "127.0.0.1"
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
REQUEST_TIMEOUT_SECONDS = 30  # a client that stalls mid-request can't hold a thread forever


@dataclass
class Response:
    body: bytes
    headers: dict = field(default_factory=dict)
    status: int = 200
    delay: float = 0  # seconds to wait before answering, to test a client's timeout
    send_length: bool = True  # False: no Content-Length, so the client only learns the size by reading it all


@dataclass(frozen=True)
class Request:
    method: str
    path: str  # including any query string, exactly as the client sent it
    status: int


def routes_from_manifest(fixture_dir):
    """Build the routes table for a captured page: the page's HTML, and a synthetic PDF for every document it links.

    Budget PDFs are believable full budgets with their captured cover page (see make_budget_pdf); other documents
    (pie charts etc.) get a page with their link text, enough for an agent that opens one by mistake to see it isn't
    a budget."""
    fixture_dir = Path(fixture_dir)
    manifest = json.loads((fixture_dir / "manifest.json").read_text())
    routes = {}
    for path, page in manifest["pages"].items():
        routes[path] = Response((fixture_dir / page["file"]).read_bytes(), dict(page["headers"]))
    for path, doc in manifest["documents"].items():
        body = make_budget_pdf(doc["page_one_text"]) if doc.get("page_one_text") else make_cover_pdf(doc["link_texts"][:1])
        routes[path] = Response(body, dict(doc["headers"]))
    return routes


def make_certificate(directory):
    """Make a self-signed certificate for 127.0.0.1. Returns (cert_path, key_path)."""
    cert, key = Path(directory) / "cert.pem", Path(directory) / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(cert), "-subj", f"/CN={HOST}", "-addext", f"subjectAltName=IP:{HOST}"],
        check=True, capture_output=True,
    )
    return cert, key


class _Handler(http.server.BaseHTTPRequestHandler):
    timeout = REQUEST_TIMEOUT_SECONDS

    def do_GET(self):
        self._respond(include_body=True)

    def do_HEAD(self):
        self._respond(include_body=False)

    def _respond(self, include_body):
        fixture = self.server.fixture
        route = fixture.routes.get(urlsplit(self.path).path)  # ignore any ?query when looking up the route
        response = route or Response(b"<html><body><h1>Not Found</h1></body></html>", {"content-type": "text/html"}, 404)
        fixture._log(Request(self.command, self.path, response.status))
        if response.delay:
            time.sleep(response.delay)

        self.send_response(response.status)
        for name, value in response.headers.items():
            if name.lower() != "content-length":
                self.send_header(name, value)
        if response.send_length:
            self.send_header("Content-Length", str(len(response.body)))
        else:
            self.close_connection = True  # the body ends when the connection closes
        self.end_headers()
        if include_body:
            self.wfile.write(response.body)

    def log_message(self, *args):
        pass  # requests are recorded in FixtureServer.requests instead of printed


class _TLSServer(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, fixture, tls_context):
        self.fixture = fixture
        self.tls_context = tls_context
        super().__init__((HOST, 0), _Handler)  # port 0: the OS picks a free port

    def get_request(self):
        # Wrap each connection in TLS, but do the handshake later in the request's own thread, so a slow or broken
        # client can't block the server from accepting other connections
        sock, address = super().get_request()
        return self.tls_context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), address

    def handle_error(self, request, client_address):
        # A failed TLS handshake or dropped connection is worth recording (it usually means a setup problem, like
        # the agent's tool not trusting the cert), but not worth a traceback in the eval output
        error = sys.exc_info()[1]
        if isinstance(error, (ssl.SSLError, ConnectionError, TimeoutError)):
            self.fixture._log_error(f"{type(error).__name__}: {error}")
        else:
            super().handle_error(request, client_address)


class FixtureServer:
    """Serve routes over HTTPS on 127.0.0.1 until the with-block ends."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        self.errors = []
        self._lock = threading.Lock()
        self._tmp = None
        self._server = None
        self.ca_cert = None

    def __enter__(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="fixture-server-")
        self.ca_cert, key = make_certificate(self._tmp.name)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.ca_cert, key)
        self._server = _TLSServer(self, context)
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self._server.shutdown()
        self._server.server_close()
        self._tmp.cleanup()

    @property
    def base_url(self):
        return f"https://{HOST}:{self._server.server_address[1]}"

    def url(self, path):
        return self.base_url + path

    def _log(self, request):
        with self._lock:
            self.requests.append(request)

    def _log_error(self, error):
        with self._lock:
            self.errors.append(error)
