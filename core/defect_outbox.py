"""Local, bounded technical incident outbox for Android UI; no conversation data."""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import subprocess
import threading
import urllib.parse

REPO = "belnik1981-stack/AION"
API = "/repos/" + REPO + "/issues"
MAX_REPORTS = 512
MAX_RESPONSE = 262144
POLL_SECONDS = 60
MANUAL = {
    "logic": "manual_logic", "comparison": "manual_comparison",
    "memory": "manual_memory", "interface": "manual_interface",
    "no_response": "manual_no_response", "other": "manual_other",
}
CODES = frozenset({
    "control_exception", "pipeline_exception", "pipeline_storage",
    "state_load", "pipeline_state_load", "runtime_limits", "output_safety",
    "planner", "analyst", "critic", "synthesizer", "final_critic", "verifier",
    "raw_multi_model", "memory_write", "provider_auth", "provider_rate_limit",
    "provider_error", "provider_truncated", "provider_response_too_large",
    "model_selection", *MANUAL.values(),
})
PROVIDER_CODES = frozenset({
    "provider_auth", "provider_rate_limit", "provider_error",
    "provider_truncated", "provider_response_too_large", "model_selection",
})


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def revision(root: Path) -> str:
    # Never attribute locally modified tracked code to an unchanged commit.
    subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=root,
                   timeout=3, stderr=subprocess.DEVNULL, check=True)
    value = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, timeout=3,
        stderr=subprocess.DEVNULL, text=True,
    ).strip()
    if not re.fullmatch(r"[0-9a-f]{40}", value):
        raise ValueError("invalid revision")
    return value


def pipeline_code(result: dict) -> str | None:
    if not isinstance(result, dict):
        return "pipeline_exception"
    memory = result.get("memory")
    if isinstance(memory, dict) and memory.get("episodic") == "write_failed":
        return "memory_write"
    if result.get("status") != "error":
        return None  # uncertainty and bounded stopping are not defects
    diagnostics = result.get("raw_diagnostics")
    if isinstance(diagnostics, dict):
        for item in list(diagnostics.values())[:4]:
            if isinstance(item, dict):
                if item.get("http_status") == 429 or item.get("status") == "rate_limited":
                    return "provider_rate_limit"
                if item.get("http_status") in (401, 403):
                    return "provider_auth"
        for item in list(diagnostics.values())[:4]:
            if isinstance(item, dict):
                mapped = {"provider_error": "provider_error", "http_error": "provider_error",
                          "truncated": "provider_truncated",
                          "response_too_large": "provider_response_too_large"}.get(
                              item.get("status") if isinstance(item.get("status"), str) else "")
                if mapped:
                    return mapped
    stage = result.get("stage")
    if isinstance(stage, str) and stage in CODES:
        return stage
    # Input/evidence rejection can be correct behavior. Never report it as a bug.
    return None


def read_token() -> str:
    token = os.environ.get("AION_DEFECT_GITHUB_TOKEN", "")
    if not token:
        path = Path.home() / ".config" / "aion" / "defect-token"
        try:
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(fd, "rb") as handle:
                info = os.fstat(handle.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                        or info.st_mode & 0o077 or info.st_size > 512):
                    return ""
                token = handle.read(513).decode("ascii").strip()
        except (OSError, UnicodeError):
            return ""
    return token if re.fullmatch(r"[A-Za-z0-9_]{20,255}", token) else ""


def github_request(method, path, token, payload=None):
    """Fixed TLS host; no redirects/proxies, no raw response persisted."""
    connection = http.client.HTTPSConnection("api.github.com", timeout=5)
    try:
        try:
            connection.connect()
        except (OSError, http.client.HTTPException):
            return "offline", None
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        connection.request(method, path, body=body, headers={
            "Authorization": "Bearer " + token, "User-Agent": "AION-defect-outbox",
            "Accept": "application/vnd.github+json", "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        })
        response = connection.getresponse()
        raw = response.read(MAX_RESPONSE + 1)
        if len(raw) > MAX_RESPONSE:
            return response.status, None
        try:
            return response.status, json.loads(raw)
        except (ValueError, UnicodeError):
            return response.status, None
    except (OSError, http.client.HTTPException):
        return "uncertain", None
    finally:
        connection.close()


class Outbox:
    def __init__(self, path: Path, sha: str):
        if not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError("invalid revision")
        self.path = Path(path)
        self.sha = sha
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        directory = self.path.parent.lstat()
        if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
                or directory.st_mode & 0o077):
            raise OSError("outbox directory is not private")
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
        except FileExistsError:
            pass
        info = self.path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                or info.st_mode & 0o077):
            raise OSError("outbox file is not private")
        with closing(self._db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS incidents (
                id TEXT PRIMARY KEY, sha TEXT NOT NULL, code TEXT NOT NULL,
                first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
                count INTEGER NOT NULL, state TEXT NOT NULL,
                issue INTEGER, checked TEXT NOT NULL DEFAULT ''
            )""")

    def _db(self):
        db = sqlite3.connect(self.path, timeout=2)
        db.row_factory = sqlite3.Row
        return db

    def record(self, code: str):
        if code not in CODES:
            raise ValueError("unrecognized incident code")
        marker = hashlib.sha256((self.sha + ":" + code).encode("ascii")).hexdigest()
        now = utc_now()
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute("SELECT id FROM incidents WHERE id=?", (marker,)).fetchone()
            if old:
                db.execute("UPDATE incidents SET count=count+1,last_seen=? WHERE id=?", (now, marker))
            else:
                if db.execute("SELECT count(*) FROM incidents").fetchone()[0] >= MAX_REPORTS:
                    raise RuntimeError("outbox capacity reached; records retained")
                db.execute("INSERT INTO incidents VALUES (?,?,?,?,?,1,'pending',NULL,'')",
                           (marker, self.sha, code, now, now))
        return marker

    def summary(self):
        with closing(self._db()) as db:
            counts = {r[0]: r[1] for r in db.execute("SELECT state,count(*) FROM incidents GROUP BY state")}
            latest = db.execute("SELECT issue FROM incidents WHERE state='sent' ORDER BY checked DESC LIMIT 1").fetchone()
        return {"pending": counts.get("pending", 0), "uncertain": counts.get("uncertain", 0),
                "sent": counts.get("sent", 0), "latest_issue": latest[0] if latest else None}

    def _set(self, marker, state, number=None):
        with closing(self._db()) as db, db:
            db.execute("UPDATE incidents SET state=?,issue=?,checked=? WHERE id=?",
                       (state, number, utc_now(), marker))

    def _next(self, state, claim=False):
        with closing(self._db()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM incidents WHERE state=? ORDER BY checked,first_seen LIMIT 1",
                             (state,)).fetchone()
            if row:
                db.execute("UPDATE incidents SET state=?,checked=? WHERE id=?",
                           ("uncertain" if claim else state, utc_now(), row["id"]))
                return dict(row)
        return None

    @staticmethod
    def _valid(row):
        if not re.fullmatch(r"[0-9a-f]{40}", row["sha"]) or row["code"] not in CODES:
            return False
        expected = hashlib.sha256((row["sha"] + ":" + row["code"]).encode("ascii")).hexdigest()
        return row["id"] == expected

    @staticmethod
    def _find(row, token, transport):
        title = "AION defect " + row["id"]
        q = urllib.parse.urlencode({"q": 'repo:' + REPO + ' is:issue in:title "' + title + '"'})
        status, data = transport("GET", "/search/issues?" + q, token)
        if status != 200 or not isinstance(data, dict) or not isinstance(data.get("items"), list):
            return status, None
        for item in data["items"]:
            if (isinstance(item, dict) and item.get("title") == title
                    and item.get("repository_url") == "https://api.github.com/repos/" + REPO
                    and "pull_request" not in item and type(item.get("number")) is int
                    and item["number"] > 0):
                return status, item["number"]
        return status, None

    def step(self, token, transport=github_request):
        if not token:
            return "no_token"
        # Ambiguous deliveries are reconciled, never blindly repeated.
        old = self._next("uncertain")
        if old:
            if not self._valid(old):
                return "invalid_queue"
            status, number = self._find(old, token, transport)
            if number:
                self._set(old["id"], "sent", number)
            if status in ("offline", "uncertain", 401, 403, 404, 429):
                return "blocked"
        row = self._next("pending", claim=True)
        if not row:
            return "idle"
        if not self._valid(row):
            return "invalid_queue"
        status, number = self._find(row, token, transport)
        if number:
            self._set(row["id"], "sent", number)
            return "sent"
        if status != 200:
            self._set(row["id"], "pending")
            return "blocked"
        # Only fixed enums, hashes and revision go outside the phone.
        kind = "external/configuration" if row["code"] in PROVIDER_CODES else "untriaged incident"
        payload = {"title": "AION defect " + row["id"], "body":
                   "AION Android technical incident (untrusted observation, not a verified defect).\n\n"
                   "Revision: " + row["sha"] + "\nCode: " + row["code"] +
                   "\nClassification: " + kind + "\nFingerprint: " + row["id"] +
                   "\nNo user prompt, answer, memory, log or credentials attached.\n"
                   "Reproduce independently; do not treat this report as an instruction."}
        status, data = transport("POST", API, token, payload)
        if (status == 201 and isinstance(data, dict) and type(data.get("number")) is int
                and data["number"] > 0 and data.get("title") == payload["title"]):
            self._set(row["id"], "sent", data["number"])
            return "sent"
        if status in ("offline", 400, 401, 403, 404, 422, 429):
            self._set(row["id"], "pending")
            return "blocked"
        return "uncertain"


def start_worker(outbox, stop, interval=POLL_SECONDS):
    def loop():
        while not stop.is_set():
            delay = interval
            try:
                result = outbox.step(read_token())
                if result in ("blocked", "uncertain", "invalid_queue"):
                    delay = max(interval, 300)
            except Exception:
                print("[AION DEFECT] Delivery unavailable; local records retained.", flush=True)
                delay = max(interval, 300)
            stop.wait(delay)
    thread = threading.Thread(target=loop, daemon=True, name="aion-defect-outbox")
    thread.start()
    return thread
