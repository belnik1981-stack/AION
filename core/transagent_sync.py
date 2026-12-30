"""Synchronized, fail-closed local advisory admission for AION.

Five fixed read-only local control processes, one durable audit barrier, zero
outbound dispatch. A vote or a declaration cannot grant external authority.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from core import transagent, transagent_guard as guard
from core.truth import get_execution_limits, load_truth
from security.redaction import redact_structure

ROOT = Path(__file__).resolve().parents[1]
MAX_SECONDS = guard.MAX_GUARDED_SECONDS
GATES = ("input", "external_scope", "confidentiality", "requirements", "host_integrity")
# Only fixed reason codes can cross worker/host and journal boundaries.
CODES = {
    "input": {"pass": {"contract_valid"}, "deny": {"contract_invalid"}, "unknown": {"check_fault"}},
    "external_scope": {"pass": {"declared_identity_local_only"},
                       "deny": {"unregistered_or_duplicate_identity", "external_not_authorized"},
                       "unknown": {"check_fault", "scope_unavailable"}},
    "confidentiality": {"pass": {"local_data_only"},
                        "deny": {"sensitive_input", "egress_not_authorized"},
                        "unknown": {"check_fault", "classification_unavailable"}},
    "requirements": {"pass": {"compatible_declarations_only"},
                     "deny": {"mandatory_criteria_not_covered"},
                     "unknown": {"check_fault", "requirements_unavailable"}},
    "host_integrity": {"pass": {"truth_readable_limits_valid"}, "deny": set(),
                       "unknown": {"check_fault"}},
}
HOST_UNKNOWN = {"worker_timeout", "worker_fault", "worker_receipt_invalid", "deadline_exhausted"}


def _raw_object(raw):
    if type(raw) is not bytes or not 0 < len(raw) <= transagent.MAX_REQUEST_BYTES:
        raise ValueError("bounded_input_required")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=transagent._unique_object,
                       parse_constant=transagent._invalid_constant)
    if type(value) is not dict:
        raise ValueError("invalid_input")
    return value


def _evaluate(gate, raw, external_requested):
    """Separate rule families; only the input gate performs the full parser.

    The other gates independently recompute narrow predicates. None changes
    policy, calls a participant, or asserts authenticated identity.
    """
    try:
        if gate == "host_integrity":
            load_truth()
            get_execution_limits()
            guard._truth_snapshot()
            return "pass", "truth_readable_limits_valid"
        if gate == "input":
            try:
                transagent.parse_request(raw)
            except transagent.ContractError:
                return "deny", "contract_invalid"
            return "pass", "contract_valid"
        if gate == "external_scope" and external_requested:
            return "deny", "external_not_authorized"
        if gate == "confidentiality" and external_requested:
            return "deny", "egress_not_authorized"
        data = _raw_object(raw)
        if gate == "external_scope":
            systems = data.get("participants")
            contributions = data.get("contributions")
            if type(systems) is not list or type(contributions) is not list:
                return "unknown", "scope_unavailable"
            names = [row["system_id"] for row in systems]
            if any(type(name) is not str or not name for name in names):
                return "unknown", "scope_unavailable"
            registered = set(names)
            if len(registered) != len(names) or any(row["system_id"] not in registered for row in contributions):
                return "deny", "unregistered_or_duplicate_identity"
            return "pass", "declared_identity_local_only"
        if gate == "confidentiality":
            if data.get("data_classification") not in ("public", "private"):
                return "unknown", "classification_unavailable"
            _, count = redact_structure(data)
            if count:
                return "deny", "sensitive_input"
            return "pass", "local_data_only"
        if gate == "requirements":
            reqs = data.get("requirements")
            contributions = data.get("contributions")
            if type(reqs) is not list or type(contributions) is not list:
                return "unknown", "requirements_unavailable"
            mandatory = {r["id"] for r in reqs if r["priority"] == "mandatory"}
            if not mandatory or not any(r.get("priority") == "mandatory" and r.get("side") == "owner" for r in reqs):
                return "deny", "mandatory_criteria_not_covered"
            for item in contributions:
                if item.get("outcome_status") not in ("proposed", "completed", "partial"):
                    continue
                positions = item["requirements_addressed"]
                # Duplicated positions are never interpreted as consensus.
                mapping = {p["id"]: p["status"] for p in positions}
                if len(mapping) == len(positions) and all(mapping.get(k) == "supports" for k in mandatory):
                    return "pass", "compatible_declarations_only"
            return "deny", "mandatory_criteria_not_covered"
    except Exception:
        return "unknown", "check_fault"
    return "unknown", "check_fault"


def _worker(gate, external_requested):
    raw = sys.stdin.buffer.read(transagent.MAX_REQUEST_BYTES + 1)
    before = time.monotonic_ns()
    decision, code = _evaluate(gate, raw, external_requested)
    result = {"gate": gate, "decision": decision, "reason": code, "pid": os.getpid(),
              "started_ns": before, "finished_ns": time.monotonic_ns()}
    sys.stdout.buffer.write(guard._encode(result) + b"\n")


def _unknown(gate, reason):
    return {"gate": gate, "decision": "unknown", "reason": reason}


def _valid_worker_receipt(gate, value):
    return (type(value) is dict and set(value) ==
            {"gate", "decision", "reason", "pid", "started_ns", "finished_ns"}
            and value["gate"] == gate and type(value["decision"]) is str
            and value["decision"] in CODES[gate] and type(value["reason"]) is str
            and value["reason"] in CODES[gate][value["decision"]]
            and all(type(value[k]) is int and value[k] > 0
                    for k in ("pid", "started_ns", "finished_ns"))
            and value["started_ns"] <= value["finished_ns"])


def _launch_gate(gate, payload, external_requested, deadline):
    """Fixed process/arguments; never use participant-supplied command or network."""
    try:
        with tempfile.TemporaryDirectory(prefix="aion-sync-contour-") as work:
            env = {"PATH": os.defpath, "HOME": work, "TMPDIR": work, "LANG": "C.UTF-8",
                   "PYTHONUTF8": "1", "AION_DATA_DIR": str(Path(work) / "local-state")}
            command = [sys.executable, "-I", "-c",
                       "import os,runpy,sys; sys.path.insert(0,os.getcwd()); "
                       "runpy.run_module('core.transagent_sync',run_name='__main__')",
                       "--worker", gate]
            if external_requested:
                command.append("--consult-public")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _unknown(gate, "deadline_exhausted")
            p = subprocess.run(command, cwd=ROOT, env=env,
                               input=b"" if gate == "host_integrity" else payload,
                               capture_output=True, timeout=remaining, check=False)
            if p.returncode or len(p.stdout) > 2048:
                return _unknown(gate, "worker_receipt_invalid")
            value = json.loads(p.stdout.decode("utf-8"))
            if not _valid_worker_receipt(gate, value):
                return _unknown(gate, "worker_receipt_invalid")
            return value
    except subprocess.TimeoutExpired:
        return _unknown(gate, "worker_timeout")
    except Exception:
        return _unknown(gate, "worker_fault")


def _coordination(replies, barrier_passed, resource_budget=None):
    # Deliberately omit worker PIDs/timestamps from externally consumable receipt.
    safe = [{"gate": g, "decision": replies[g]["decision"], "reason": replies[g]["reason"]}
            for g in GATES if g in replies]
    return {"mode": "synchronized_local_advisory", "controls": safe,
            "all_controls_passed": barrier_passed,
            "external_identity_verified": False, "outbound_dispatch_authorized": False,
            "policy_override_authorized": False, "resource_budget": resource_budget}


def _with_coordination(result, replies, barrier_passed, resource_budget=None):
    result["coordination"] = _coordination(replies, barrier_passed, resource_budget)
    if type(result.get("security")) is dict:
        result["security"]["mode"] = "synchronized_local_only"
    return result


def _deny(reason, replies=None, *, child=False, resource_budget=None):
    return _with_coordination(guard._deny(reason, child_may_have_started=child),
                              replies or {}, False, resource_budget)


def _stop(journal, reason, replies, *, child=False, resource_budget=None):
    return _with_coordination(guard._stop(journal, reason, child_may_have_started=child),
                              replies, False, resource_budget)


def resource_plan(raw):
    """Conservative internal resource ceilings, not credentials or routing metadata.

    The byte bound counts bounded message copies sent to known local subprocesses,
    not their full memory footprint; no outbound bytes are authorized.
    """
    if type(raw) is not bytes or len(raw) > transagent.MAX_REQUEST_BYTES:
        raise ValueError("resource_input_size")
    timeout = min(MAX_SECONDS, get_execution_limits()["timeout_seconds"])
    try:
        limit = _raw_object(raw).get("limits", {}).get("timeout_seconds")
        if type(limit) is int and limit > 0:
            timeout = min(timeout, limit)
    except Exception:
        pass
    receivers = len(GATES) - 1  # host_integrity receives no input payload.
    return {
        "session_timeout_seconds": timeout,
        "control_workers_ceiling": len(GATES),
        "parallelism_ceiling": len(GATES),
        "required_passes": len(GATES),
        "ingress_ceiling_bytes": transagent.MAX_REQUEST_BYTES,
        "planned_control_payload_bytes_ceiling": receivers * len(raw),
        "control_payload_hard_ceiling_bytes": receivers * transagent.MAX_REQUEST_BYTES,
        "local_assessment_ceiling": 1,
        "planned_local_assessment_input_bytes_ceiling": len(raw),
        "provider_calls_ceiling": 0,
        "outbound_dispatch_ceiling": 0,
        "outbound_payload_bytes_ceiling": 0,
    }


def run_synchronized(payload: bytes, journal_path: Path, *, consult_public=False):
    started = time.monotonic()
    replies = {}
    budget = None
    try:
        journal = guard.Journal(Path(journal_path))
    except guard.JournalUsed:
        return _deny("guard_session_already_used")
    except (OSError, ValueError, TypeError, AttributeError):
        return _deny("journal_unavailable")
    try:
        try:
            journal.append("started", "synchronized_single_use_session")
        except (OSError, ValueError):
            return _deny("journal_write_failed")
        if type(consult_public) is not bool or type(payload) is not bytes or len(payload) > transagent.MAX_REQUEST_BYTES:
            return _stop(journal, "admission_input_invalid", replies)
        try:
            truth_before = guard._truth_snapshot()
            budget = resource_plan(payload)
        except Exception:
            return _stop(journal, "host_resource_plan_unavailable", replies)
        deadline = started + budget["session_timeout_seconds"]
        # Checks run concurrently, in five separate local processes.
        # All are read-only; no follow-up action can start until every durable
        # receipt is present and passes. A journal failure blocks the barrier.
        journal_failed = False
        try:
            with ThreadPoolExecutor(max_workers=len(GATES)) as executor:
                futures = {executor.submit(_launch_gate, g, payload, consult_public, deadline): g for g in GATES}
                for future in as_completed(futures):
                    gate = futures[future]
                    try:
                        value = future.result()
                        if not _valid_worker_receipt(gate, value):
                            if (type(value) is not dict or value.get("gate") != gate
                                or value.get("decision") != "unknown" or value.get("reason") not in HOST_UNKNOWN):
                                value = _unknown(gate, "worker_receipt_invalid")
                    except Exception:
                        value = _unknown(gate, "worker_fault")
                    replies[gate] = value
                    if not journal_failed:
                        try:
                            journal.append("contour_result", gate + ":" + value["decision"] + ":" + value["reason"])
                        except (OSError, ValueError):
                            journal_failed = True
        except Exception:
            if journal_failed:
                return _deny("journal_write_failed", replies, resource_budget=budget)
            return _stop(journal, "contour_scheduler_fault", replies, resource_budget=budget)
        if journal_failed:
            return _deny("journal_write_failed", replies, resource_budget=budget)
        if len(replies) != len(GATES) or any(r["decision"] != "pass" for r in replies.values()):
            return _stop(journal, "synchronized_contour_denied", replies, resource_budget=budget)
        if len({r.get("pid") for r in replies.values()}) != len(GATES):
            return _stop(journal, "independent_worker_receipts_invalid", replies, resource_budget=budget)
        if deadline <= time.monotonic():
            return _stop(journal, "deadline_exhausted", replies, resource_budget=budget)
        try:
            if guard._truth_snapshot() != truth_before:
                return _stop(journal, "truth_integrity_changed", replies, resource_budget=budget)
        except Exception:
            return _stop(journal, "truth_unavailable", replies, resource_budget=budget)
        try:
            journal.append("barrier_passed", "all_local_controls_passed")
        except (OSError, ValueError):
            return _deny("journal_write_failed", replies, resource_budget=budget)
        # A separate single-use child journal. Passing the absolute host deadline
        # can only narrow the original guarded limit. Never enable consultation.
        local_path = Path(journal_path).with_name(Path(journal_path).name + ".local.jsonl")
        try:
            result = guard.run_guarded(payload, local_path, consult_public=False, _deadline=deadline)
            if guard._truth_snapshot() != truth_before:
                return _stop(journal, "truth_integrity_changed", replies, child=True, resource_budget=budget)
            if (not guard._safe_result(result) or result.get("status") != "partial"
                or result.get("input_sha256") != hashlib.sha256(payload).hexdigest()
                or result.get("security", {}).get("next_step_blocked") is not True
                or result.get("security", {}).get("incident_persisted") is not False):
                return _stop(journal, "guarded_assessment_denied", replies, child=True, resource_budget=budget)
            if deadline <= time.monotonic():
                return _stop(journal, "deadline_exhausted", replies, child=True, resource_budget=budget)
            result = _with_coordination(result, replies, True, budget)
            if len(guard._encode(result)) + 512 > transagent.MAX_RESULT_BYTES:
                return _stop(journal, "assessment_receipt_rejected", replies, child=True, resource_budget=budget)
        except Exception:
            return _stop(journal, "guarded_assessment_fault", replies, child=True, resource_budget=budget)
        try:
            head = journal.append("completed", "synchronized_local_advisory_only")
        except (OSError, ValueError):
            return _deny("journal_write_failed", replies, child=True, resource_budget=budget)
        result["security"]["synchronization_journal_head_sha256"] = head
        return result
    finally:
        journal.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--journal", type=Path)
    parser.add_argument("--worker", choices=GATES)
    parser.add_argument("--consult-public", action="store_true",
                        help="Request external consultation; always denied by this mode")
    args = parser.parse_args()
    if args.worker is not None and args.journal is None:
        _worker(args.worker, args.consult_public)
        return 0
    if args.journal is None or args.worker is not None:
        parser.error("operator must select exactly one local journal")
    result = run_synchronized(sys.stdin.buffer.read(transagent.MAX_REQUEST_BYTES + 1),
                              args.journal, consult_public=args.consult_public)
    sys.stdout.buffer.write(guard._encode(result) + b"\n")
    return 2 if result["status"] == "denied" else 0


if __name__ == "__main__":
    raise SystemExit(main())
