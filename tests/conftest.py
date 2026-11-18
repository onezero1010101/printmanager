import pytest

from printmanager import create_app
from printmanager.db import add_user


@pytest.fixture
def app(tmp_path):
    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test",
            "DATABASE": str(tmp_path / "test.db"),
            "UPLOAD_FOLDER": str(tmp_path / "uploads"),
        }
    )
    with app.app_context():
        add_user("alice", "pw-alice")
        add_user("bob", "pw-bob")
    return app


@pytest.fixture
def client(app):
    return app.test_client()


class Session:
    """Test client wrapper that attaches the CSRF token to every POST."""

    def __init__(self, client):
        self.client = client

    def token(self):
        self.client.get("/login")
        with self.client.session_transaction() as s:
            return s["_csrf"]

    def get(self, *args, **kwargs):
        return self.client.get(*args, **kwargs)

    def post(self, url, data=None, **kwargs):
        data = dict(data or {})
        data["_csrf"] = self.token()
        return self.client.post(url, data=data, **kwargs)

    def login(self, username="alice", password="pw-alice"):
        return self.post(
            "/login", data={"username": username, "password": password}
        )


@pytest.fixture
def auth(client):
    s = Session(client)
    s.login()
    return s


@pytest.fixture(autouse=True)
def _fresh_spoolman_cache():
    from printmanager import spoolman

    spoolman.clear_cache()
    yield
    spoolman.clear_cache()


@pytest.fixture
def spoolman_server():
    from fake_spoolman import FakeSpoolman, spool

    server = FakeSpoolman([
        spool(1, 4, "Black", "PLA", "000000", remaining=740),
        spool(2, 4, "Black", "PLA", "000000", remaining=100),   # same filament: merged
        spool(3, 7, "Black", "PLA", "000000", vendor="Other"),  # same look, other filament id: merged
        spool(4, 5, "Red", "PETG", "ff0000"),
        spool(5, 6, "Old", "PLA", "00ff00", archived=True),     # archived: skipped
        spool(6, 8, "Empty", "PLA", "0000ff", remaining=0),     # empty: skipped
        spool(7, 9, "Shelf", "PLA", "ffffff", location="Shed"), # other location
        spool(8, 10, "Rainbow", "PLA", "", multi_color_hexes="ff0000,00ff00"),
        spool(9, 11, "Weird", "PLA", "red;x"),                  # invalid hex: no color
    ])
    yield server
    server.stop()


@pytest.fixture
def bob(app):
    s = Session(app.test_client())
    s.login("bob", "pw-bob")
    return s


@pytest.fixture
def notify_server(app):
    """Fake Pushover + webhook receiver. Requests are recorded in .requests."""
    import json
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import parse_qs

    from printmanager import notify

    class Server:
        requests = []
        fail_with = None   # e.g. 500 to make every call fail

    server = Server()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
            parsed = parse_qs(body) if self.path.startswith("/pushover") else json.loads(body)
            server.requests.append((self.path, parsed, dict(self.headers)))
            if server.fail_with:
                self.send_response(server.fail_with)
                self.end_headers()
                return
            reply = b'{"status":1}' if self.path.startswith("/pushover") else b"ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(reply)))
            self.end_headers()
            self.wfile.write(reply)

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_port}"
    server.pushover_url = base + "/pushover"
    server.webhook_url = base + "/hook"
    app.config["PUSHOVER_API_URL"] = server.pushover_url
    original = notify._opener
    notify._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    yield server
    notify._opener = original
    httpd.shutdown()
    httpd.server_close()
