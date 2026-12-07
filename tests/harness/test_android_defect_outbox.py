"""Offline incident delivery and real loopback UI regression tests."""
from http.client import HTTPConnection
from http.server import HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import urlencode
from unittest.mock import patch

import server
from core.defect_outbox import Outbox, REPO, API, pipeline_code, read_token
from providers.base import ProviderHTTPError

SHA = "a" * 40
TOKEN = "synthetic_test_credential"
SENSITIVE = "private prompt and answer must never leave"
assert pipeline_code({"status": "ok", "final_answer": SENSITIVE}) is None
assert pipeline_code({"status": "error", "stage": "input_safety"}) is None
assert pipeline_code({"status": "error", "stage": "evidence_bridge"}) is None
assert pipeline_code({"status": "rotations_exhausted"}) is None
assert pipeline_code({"status": "error", "stage": "raw_multi_model",
                      "raw_diagnostics": {"private_model": {"http_status": 429}}}) == "provider_rate_limit"
assert pipeline_code({"status": "error", "stage": "critic", "detail": SENSITIVE}) == "critic"
assert server.exception_code(ProviderHTTPError(401, SENSITIVE), "control_exception") == "provider_auth"

with TemporaryDirectory() as tmp:
    path = Path(tmp) / "private" / "queue.sqlite3"
    outbox = Outbox(path, SHA)
    fingerprint = outbox.record("critic")
    assert outbox.record("critic") == fingerprint
    assert outbox.summary()["pending"] == 1
    assert path.stat().st_mode & 0o077 == 0
    assert Outbox(path, SHA).summary()["pending"] == 1
    assert outbox.step("") == "no_token"
    try:
        outbox.record(SENSITIVE)
        raise AssertionError("untrusted content was accepted")
    except ValueError:
        pass

    calls = []

    def offline(method, url, token, payload=None):
        calls.append(method)
        return "offline", None

    assert outbox.step(TOKEN, offline) == "blocked"
    assert outbox.summary()["pending"] == 1
    assert calls == ["GET"]

    def failed_auth(method, url, token, payload=None):
        return (200, {"items": []}) if method == "GET" else (401, None)

    assert outbox.step(TOKEN, failed_auth) == "blocked"
    assert outbox.summary()["pending"] == 1

    sent = []

    def lost_response(method, url, token, payload=None):
        if method == "GET":
            return 200, {"items": []}
        assert url == API
        assert payload["title"] == "AION defect " + fingerprint
        assert SHA in payload["body"] and "Code: critic" in payload["body"]
        assert SENSITIVE not in str(payload) and TOKEN not in str(payload)
        sent.append(payload)
        return "uncertain", None

    assert outbox.step(TOKEN, lost_response) == "uncertain"
    assert Outbox(path, SHA).summary()["uncertain"] == 1

    def no_match(method, url, token, payload=None):
        assert method == "GET"  # do not repeat an ambiguous POST
        return 200, {"items": []}

    assert outbox.step(TOKEN, no_match) == "idle"
    assert len(sent) == 1

    def reconcile(method, url, token, payload=None):
        assert method == "GET"
        return 200, {"items": [{"title": "AION defect " + fingerprint,
                                "repository_url": "https://api.github.com/repos/" + REPO,
                                "number": 123}]}

    assert outbox.step(TOKEN, reconcile) == "idle"
    assert outbox.summary()["sent"] == 1
    assert outbox.summary()["latest_issue"] == 123

    second = outbox.record("manual_logic")

    def success(method, url, token, payload=None):
        if method == "GET":
            return 200, {"items": []}
        return 201, {"title": payload["title"], "number": 124}

    assert second != fingerprint
    assert outbox.step(TOKEN, success) == "sent"
    assert outbox.summary()["sent"] == 2
    assert SENSITIVE.encode() not in path.read_bytes()
    assert TOKEN.encode() not in path.read_bytes()

    # Same incident on a different revision must not be conflated.
    assert Outbox(path, "b" * 40).record("critic") != fingerprint


class QuietHandler(server.AionHandler):
    def log_message(self, *_):
        pass


def request(port, method, path, data=None):
    connection = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        body = urlencode(data) if data is not None else None
        headers = {"Content-Type": "application/x-www-form-urlencoded"} if body is not None else {}
        connection.request(method, path, body, headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


with TemporaryDirectory() as tmp:
    outbox = Outbox(Path(tmp) / "private" / "queue.sqlite3", SHA)
    with patch.object(server, "DEFECTS", outbox), patch.object(server, "read_token", return_value=""), \
         patch.object(server, "get_execution_limits", return_value={}), \
         patch.object(server, "load_state", return_value={}), \
         patch.object(server, "load_pipeline_state", return_value={}), \
         patch.object(server, "save_pipeline_state"), \
         patch.object(server, "run_cycle", side_effect=ProviderHTTPError(401, SENSITIVE)), \
         patch.object(server, "run_pipeline", return_value={"status": "error", "stage": "critic",
                                                           "detail": SENSITIVE}):
        httpd = HTTPServer(("127.0.0.1", 0), QuietHandler)
        port = httpd.server_address[1]
        thread = Thread(target=httpd.serve_forever)
        thread.start()
        try:
            status, body = request(port, "GET", "/")
            assert status == 200 and b"DEFECTS" in body and server.CSRF.encode() in body
            assert request(port, "POST", "/defect", {"category": "logic"})[0] == 403
            assert request(port, "POST", "/run", {"user_prompt": SENSITIVE})[0] == 403
            assert request(port, "POST", "/defect", {"category": SENSITIVE, "csrf": server.CSRF})[0] == 400
            assert outbox.summary()["pending"] == 0
            assert request(port, "POST", "/defect", {"category": "logic", "csrf": server.CSRF})[0] == 303
            assert request(port, "POST", "/run", {"user_prompt": SENSITIVE, "csrf": server.CSRF})[0] == 303
            assert request(port, "POST", "/pipeline", {"user_prompt": SENSITIVE, "csrf": server.CSRF})[0] == 303
            assert outbox.summary()["pending"] == 3
            assert SENSITIVE.encode() not in outbox.path.read_bytes()
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)
            assert not thread.is_alive()

print("ANDROID DEFECT OUTBOX TEST: PASS")
