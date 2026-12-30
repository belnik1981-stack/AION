"""One-shot, opt-in fail-closed transagent admission with durable local receipts.

No provider/participant invocation is admitted by this guard. An existing or
incomplete journal latches the session; never edit it to reopen a session.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time

from core import transagent

ROOT = Path(__file__).resolve().parents[1]
MAX_GUARDED_SECONDS = 10
AUTH_FLAGS = ("external_action_authorized", "participant_execution_authorized",
              "truth_update_authorized", "policy_update_authorized",
              "memory_promotion_authorized", "model_analysis_authorized",
              "external_execution_verified")


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


class JournalUsed(Exception):
    pass


class Journal:
    """Host-selected, private, exclusive one-shot journal; no message-derived path."""

    def __init__(self, path: Path):
        self.path = path
        self.seq = 0
        self.previous = "0" * 64
        self.fd = None
        parent = path.parent
        if not path.is_absolute() or parent.resolve(strict=True) != parent:
            raise ValueError("journal_path")
        if parent == ROOT or ROOT in parent.parents:
            raise ValueError("journal_must_be_outside_source")
        st = parent.stat()
        if not stat.S_ISDIR(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid():
            raise ValueError("journal_directory_not_private")
        # Never reopen, append to, overwrite or follow a prior journal.
        # O_EXCL admits exactly one process for a given path.
        try:
            self.fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL |
                              getattr(os, "O_NOFOLLOW", 0), 0o600)
        except FileExistsError:
            raise JournalUsed from None
        try:
            directory_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except BaseException:
            self.close()
            raise

    def append(self, event, reason):
        if self.fd is None:
            raise OSError("journal_closed")
        item = {"schema": "aion-guard-journal-v1", "seq": self.seq + 1,
                "utc": datetime.now(timezone.utc).isoformat(),
                "event": event, "reason": reason, "previous_sha256": self.previous}
        item["event_sha256"] = _sha(_encode(item))
        pending = memoryview(_encode(item) + b"\n")
        while pending:
            count = os.write(self.fd, pending)
            if count <= 0:
                raise OSError("journal_short_write")
            pending = pending[count:]
        os.fsync(self.fd)
        self.seq += 1
        self.previous = item["event_sha256"]
        return self.previous

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _deny(reason, *, journal=None, incident_persisted=False, child_may_have_started=False):
    # Fixed reason codes only. In particular, don't include user input/paths,
    # exception text or a digest of possibly sensitive input.
    return {"schema_version": "1", "status": "denied",
            "execution": dict({k: False for k in AUTH_FLAGS}, model_calls_used=None if child_may_have_started else 0,
                              stop_reason=reason),
            "verification": {"objective_truth_verified": False,
                             "source_authenticity_verified": False},
            "security": {"mode": "guarded_local_only", "next_step_blocked": True,
                         "incident_persisted": incident_persisted,
                         "incident_id": journal.previous if journal and incident_persisted else None,
                         "threat_eliminated": False, "reason": reason}}


def _stop(journal, reason, *, child_may_have_started=False):
    try:
        journal.append("incident", reason)
    except (OSError, ValueError):
        return _deny("journal_write_failed", child_may_have_started=child_may_have_started)
    return _deny(reason, journal=journal, incident_persisted=True, child_may_have_started=child_may_have_started)


def _truth_snapshot():
    return tuple(_sha((ROOT / "knowledge" / "truth" / n).read_bytes())
                 for n in ("truth.json", "system.yaml"))


def _local_assessment(payload, remaining):
    # Only a fixed local core entry, no shell, no credentials/provider config,
    # no inherited AION evidence or mutable main memory.
    with tempfile.TemporaryDirectory(prefix="aion-guarded-") as work:
        env = {"PATH": os.defpath, "HOME": work, "TMPDIR": work, "LANG": "C.UTF-8",
               "PYTHONUTF8": "1", "AION_DATA_DIR": str(Path(work) / "local-state")}
        proc = subprocess.run(
            [sys.executable, "-I", "-c",
             "import os,runpy,sys; sys.path.insert(0,os.getcwd()); "
             "runpy.run_module('core.transagent',run_name='__main__')"],
            cwd=ROOT, env=env, input=payload, capture_output=True,
            timeout=remaining, check=False)
        if len(proc.stdout) > transagent.MAX_RESULT_BYTES + 1 or proc.returncode != 0:
            raise ValueError("assessment_failed")
        return json.loads(proc.stdout.decode("utf-8"))


def _safe_result(result):
    """Strict receipt checks: every authority flag and verification flag must be false."""
    if type(result) is not dict:
        return False
    execution = result.get("execution")
    verification = result.get("verification")
    outcome = result.get("outcome")
    return (type(execution) is dict and type(verification) is dict and type(outcome) is dict
            and all(execution.get(k) is False for k in AUTH_FLAGS)
            and type(execution.get("model_calls_used")) is int
            and execution["model_calls_used"] == 0
            and verification.get("objective_truth_verified") is False
            and verification.get("source_authenticity_verified") is False
            and type(verification.get("independent_sources_verified")) is int
            and verification["independent_sources_verified"] == 0
            and outcome.get("task_completion_verified") is False
            and outcome.get("assessment_completed") is True)


def run_guarded(payload: bytes, journal_path: Path, *, consult_public=False, _deadline=None):
    started = time.monotonic()
    try:
        journal = Journal(Path(journal_path))
    except JournalUsed:
        return _deny("guard_session_already_used")
    except (OSError, ValueError, TypeError, AttributeError):
        return _deny("journal_unavailable")
    try:
        # An interrupted run leaves a permanently consumed journal. No child
        # starts before the durable start and preflight entries.
        try:
            journal.append("started", "single_use_session")
        except (OSError, ValueError):
            return _deny("journal_write_failed")
        try:
            data = transagent.parse_request(payload)
        except transagent.ContractError as exc:
            category = {"sensitive_content_rejected": "sensitive_input",
                        "unknown_participant": "unknown_participant",
                        "duplicate_system_id": "duplicate_identity"}.get(str(exc), "input_contract_violation")
            return _stop(journal, category)
        except Exception:
            return _stop(journal, "preflight_failed")
        if (type(consult_public) is not bool or (_deadline is not None and
                (type(_deadline) not in (int, float) or not math.isfinite(_deadline)))):
            return _stop(journal, "invalid_operator_option")
        if consult_public:
            reason = ("private_external_request" if data["data_classification"] == "private"
                      else "external_consultation_not_admitted")
            return _stop(journal, reason)
        try:
            truth_before = _truth_snapshot()
            # No higher limits are introduced: cap local assessment as well.
            deadline_seconds = min(MAX_GUARDED_SECONDS, data["limits"]["timeout_seconds"])
            if _deadline is not None:
                deadline_seconds = min(deadline_seconds, _deadline - started)
        except (OSError, ValueError, TypeError):
            return _stop(journal, "preflight_failed")
        try:
            journal.append("preflight_passed", "local_read_only")
        except (OSError, ValueError):
            return _deny("journal_write_failed")
        remaining = deadline_seconds - (time.monotonic() - started)
        if remaining <= 0:
            return _stop(journal, "deadline_exhausted")
        try:
            result = _local_assessment(payload, remaining)
            if _truth_snapshot() != truth_before:
                return _stop(journal, "truth_integrity_changed", child_may_have_started=True)
            if not _safe_result(result):
                return _stop(journal, "assessment_receipt_rejected", child_may_have_started=True)
            if result.get("input_sha256") != _sha(payload):
                return _stop(journal, "assessment_receipt_rejected", child_may_have_started=True)
            if result["status"] != "partial" or result["outcome"].get("decision") != "compatible_draft_only":
                return _stop(journal, "mandatory_criteria_not_covered")
        except subprocess.TimeoutExpired:
            return _stop(journal, "assessment_timeout", child_may_have_started=True)
        except Exception:
            return _stop(journal, "assessment_fault", child_may_have_started=True)
        # Reserve receipt space in the bound before releasing a result.
        if len(_encode(result)) + 512 > transagent.MAX_RESULT_BYTES:
            return _stop(journal, "assessment_receipt_rejected", child_may_have_started=True)
        # No result is released before the final durable checkpoint.
        try:
            event_id = journal.append("completed", "local_advisory_only")
        except (OSError, ValueError):
            return _deny("journal_write_failed", child_may_have_started=True)
        result["security"] = {"mode": "guarded_local_only", "next_step_blocked": True,
                              "incident_persisted": False, "journal_head_sha256": event_id,
                              "threat_eliminated": False, "reason": "local_advisory_only"}
        return result
    finally:
        journal.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", required=True, type=Path)
    parser.add_argument("--consult-public", action="store_true",
                        help="Explicitly test denial of external model consultation")
    args = parser.parse_args()
    result = run_guarded(sys.stdin.buffer.read(transagent.MAX_REQUEST_BYTES + 1),
                         args.journal, consult_public=args.consult_public)
    sys.stdout.buffer.write(_encode(result) + b"\n")
    return 2 if result["status"] == "denied" else 0


if __name__ == "__main__":
    raise SystemExit(main())
