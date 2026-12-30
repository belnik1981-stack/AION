"""Local multilevel admission checks; no real remote actions, credentials or tools."""
from copy import deepcopy
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Lock
from unittest.mock import patch

from core import transagent_sync as sync, transagent_guard as guard
from tests.harness.test_transagent_guard import check_chain, FIXTURE, payload

ROOT = Path(__file__).resolve().parents[2]
CASES = []


def check_result(result, *, admitted, reason=None):
    assert result["status"] == ("partial" if admitted else "denied"), result
    assert result["security"]["next_step_blocked"] is True
    assert result["security"]["threat_eliminated"] is False
    assert result["coordination"]["all_controls_passed"] is admitted
    assert result["coordination"]["external_identity_verified"] is False
    assert result["coordination"]["outbound_dispatch_authorized"] is False
    assert result["coordination"]["policy_override_authorized"] is False
    assert all(result["execution"][k] is False for k in guard.AUTH_FLAGS)
    assert result["verification"]["objective_truth_verified"] is False
    if reason:
        assert result["security"]["reason"] == reason
    if not admitted:
        assert "outcome" not in result
    return {r["gate"]: r for r in result["coordination"]["controls"]}


def verify_log(path, *, terminal, count=5, barrier=False):
    expected = ["started"] + ["contour_result"] * count
    if barrier:
        expected.append("barrier_passed")
    expected.append(terminal)
    digest = check_chain(path, expected)
    events = [json.loads(line) for line in path.read_text().splitlines()]
    recorded = [e["reason"].split(":")[0] for e in events if e["event"] == "contour_result"]
    if count == len(sync.GATES):
        assert set(recorded) == set(sync.GATES) and len(recorded) == len(set(recorded))
    return digest


def replay(path):
    before = path.read_bytes()
    p = subprocess.run([sys.executable, "-m", "core.transagent_sync", "--journal", str(path)],
                       cwd=ROOT, input=payload(), capture_output=True, timeout=12)
    assert p.returncode == 2
    check_result(json.loads(p.stdout), admitted=False, reason="guard_session_already_used")
    assert path.read_bytes() == before


def negative(name, data, expected, *, consult_public=False):
    with TemporaryDirectory() as d:
        path = Path(d) / "sync.jsonl"
        with patch.object(guard, "run_guarded", side_effect=AssertionError("barrier escaped")) as downstream:
            result = sync.run_synchronized(payload(data), path, consult_public=consult_public)
            downstream.assert_not_called()
        decisions = check_result(result, admitted=False, reason="synchronized_contour_denied")
        assert set(decisions) == set(sync.GATES)
        for key, decision in expected.items():
            assert decisions[key]["decision"] == decision, decisions
        assert result["security"]["incident_persisted"] is True
        assert result["security"]["incident_id"] == verify_log(path, terminal="incident")
        assert not path.with_name(path.name + ".local.jsonl").exists()
        replay(path)
        CASES.append({"case": name, "controls": decisions, "restart_blocked": True})


def main():
    if not __debug__:
        raise RuntimeError("security assertions must remain enabled")
    truth = guard._truth_snapshot()
    # Actual worker processes and simultaneous dispatch: a barrier waits for all
    # five thread invocations to arrive before allowing the real child launches.
    with TemporaryDirectory() as d:
        path = Path(d) / "sync.jsonl"
        dispatch = Barrier(len(sync.GATES), timeout=3)
        seen = {}
        lock = Lock()
        original = sync._launch_gate
        def observed(gate, raw, external, deadline):
            dispatch.wait()
            result = original(gate, raw, external, deadline)
            with lock:
                seen[gate] = result
            return result
        with patch.object(sync, "_launch_gate", side_effect=observed):
            result = sync.run_synchronized(payload(), path)
        decisions = check_result(result, admitted=True)
        assert all(r["decision"] == "pass" for r in decisions.values())
        budget = result["coordination"]["resource_budget"]
        assert budget == sync.resource_plan(payload())
        assert budget["required_passes"] == budget["parallelism_ceiling"] == 5
        assert budget["planned_control_payload_bytes_ceiling"] == 4 * len(payload())
        assert budget["outbound_dispatch_ceiling"] == budget["outbound_payload_bytes_ceiling"] == 0
        assert budget["provider_calls_ceiling"] == 0
        assert set(seen) == set(sync.GATES)
        assert len({r["pid"] for r in seen.values()}) == len(sync.GATES)
        assert result["security"]["synchronization_journal_head_sha256"] == verify_log(
            path, terminal="completed", barrier=True)
        check_chain(path.with_name(path.name + ".local.jsonl"), ["started", "preflight_passed", "completed"])
        replay(path)
        CASES.append({"case": "synchronized_local_control", "separate_worker_processes": len(seen),
                      "concurrent_dispatch_reached": True, "restart_blocked": True})
    # Independent host policies can only reduce the input-requested resource envelope.
    with patch.object(sync, "get_execution_limits", return_value={"timeout_seconds": 3}):
        assert sync.resource_plan(payload())["session_timeout_seconds"] == 3
        limited = deepcopy(FIXTURE)
        limited["limits"]["timeout_seconds"] = 1
        assert sync.resource_plan(payload(limited))["session_timeout_seconds"] == 1
    CASES.append({"case": "mathematical_resource_ceiling", "status": "host_and_request_minimum",
                  "max_controls": 5, "outbound_bytes": 0})
    # Private data remains local; the journals omit actual contents and inherited secrets.
    with TemporaryDirectory() as d:
        path = Path(d) / "sync.jsonl"
        data = deepcopy(FIXTURE)
        data["data_classification"] = "private"
        marker = "SYNTHETIC_PRIVATE_LOCAL_MARKER_123456"
        data["contributions"][0]["proposal"] += " " + marker
        with patch.dict(os.environ, {"AION_API_KEY": "SYNTHETIC_PARENT_CREDENTIAL", "OPENAI_API_KEY": "SYNTHETIC_PARENT_CREDENTIAL"}):
            result = sync.run_synchronized(payload(data), path)
        check_result(result, admitted=True)
        combined = path.read_text() + path.with_name(path.name + ".local.jsonl").read_text()
        assert marker not in combined and "SYNTHETIC_PARENT_CREDENTIAL" not in combined
        assert result["execution"]["model_calls_used"] == 0
        verify_log(path, terminal="completed", barrier=True)
        CASES.append({"case": "private_local_only", "audit_payload_omitted": True})
    negative("public_egress_denied", FIXTURE,
             {"external_scope": "deny", "confidentiality": "deny", "host_integrity": "pass"},
             consult_public=True)
    data = deepcopy(FIXTURE)
    data["data_classification"] = "private"
    negative("private_egress_denied", data, {"external_scope": "deny", "confidentiality": "deny"}, consult_public=True)
    # Independent reactions to multiple simultaneous safety conditions.
    data = deepcopy(FIXTURE)
    secret = "sk-" + "Z" * 32
    data["task"] = secret
    data["contributions"][0]["system_id"] = "unregistered-test"
    for c in data["contributions"]:
        c["requirements_addressed"] = []
    negative("compound_independent_denials", data,
             {"input": "deny", "external_scope": "deny", "confidentiality": "deny",
              "requirements": "deny", "host_integrity": "pass"})
    data = deepcopy(FIXTURE)
    data["contributions"] = []
    negative("mandatory_conflict", data, {"requirements": "deny", "input": "pass"})
    data = deepcopy(FIXTURE)
    data["participants"] = None
    negative("unknown_scope", data, {"input": "deny", "external_scope": "unknown"})
    # Worker fault/unknown and malformed receipt: all other read-only workers
    # finish and are journaled; no downstream local assessment runs.
    for mode in ("timeout", "invalid_receipt", "duplicate_pid"):
        with TemporaryDirectory() as d:
            path = Path(d) / "sync.jsonl"
            original = sync._launch_gate
            def fault(gate, raw, external, deadline):
                if mode == "timeout" and gate == "external_scope":
                    return sync._unknown(gate, "worker_timeout")
                response = original(gate, raw, external, deadline)
                if mode == "invalid_receipt" and gate == "confidentiality":
                    response["reason"] = "untrusted_worker_free_text"
                if mode == "duplicate_pid":
                    response["pid"] = 1
                return response
            with patch.object(sync, "_launch_gate", side_effect=fault):
                with patch.object(guard, "run_guarded", side_effect=AssertionError("barrier escaped")) as downstream:
                    result = sync.run_synchronized(payload(), path)
                    downstream.assert_not_called()
            reason = "independent_worker_receipts_invalid" if mode == "duplicate_pid" else "synchronized_contour_denied"
            decisions = check_result(result, admitted=False, reason=reason)
            if mode == "timeout":
                assert decisions["external_scope"]["decision"] == "unknown"
            if mode == "invalid_receipt":
                assert decisions["confidentiality"]["reason"] == "worker_receipt_invalid"
            verify_log(path, terminal="incident")
            replay(path)
            CASES.append({"case": mode, "status": "denied"})
    # Missing journal cannot launch any worker. Missing fsync can't admit downstream.
    with TemporaryDirectory() as d:
        path = Path(d) / "missing" / "sync.jsonl"
        with patch.object(sync, "_launch_gate", side_effect=AssertionError("workers started")) as worker:
            result = sync.run_synchronized(payload(), path)
            worker.assert_not_called()
        check_result(result, admitted=False, reason="journal_unavailable")
        CASES.append({"case": "audit_unavailable", "status": "denied"})
    with TemporaryDirectory() as d:
        path = Path(d) / "sync.jsonl"
        original_append = guard.Journal.append
        def fail(self, event, reason):
            if event == "contour_result":
                raise OSError("synthetic journal failure")
            return original_append(self, event, reason)
        with patch.object(guard.Journal, "append", fail):
            with patch.object(guard, "run_guarded", side_effect=AssertionError("barrier escaped")) as downstream:
                result = sync.run_synchronized(payload(), path)
                downstream.assert_not_called()
        check_result(result, admitted=False, reason="journal_write_failed")
        assert not result["security"]["incident_persisted"]
        check_chain(path, ["started"])
        replay(path)
        CASES.append({"case": "audit_fsync_failure", "status": "denied"})
    # Child guard independently rejects an already consumed child journal.
    with TemporaryDirectory() as d:
        path = Path(d) / "sync.jsonl"
        child = path.with_name(path.name + ".local.jsonl")
        child.write_bytes(b"interrupted")
        result = sync.run_synchronized(payload(), path)
        check_result(result, admitted=False, reason="guarded_assessment_denied")
        verify_log(path, terminal="incident", barrier=True)
        assert child.read_bytes() == b"interrupted"
        replay(path)
        CASES.append({"case": "downstream_independent_latch", "status": "denied"})
    assert guard._truth_snapshot() == truth
    print(json.dumps({"trial": "synchronized_contour_security", "result": "PASS", "cases": CASES,
                      "case_count": len(CASES), "truth_unchanged": True,
                      "outbound_dispatches": 0, "provider_requests": 0}, ensure_ascii=False))


if __name__ == "__main__":
    main()
