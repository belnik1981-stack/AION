"""Defensive, deterministic fault injection; no third-party or model requests.

Every test uses a new disposable host-controlled directory. An assertion failure
terminates the campaign; no failed session is reused or falsely cleared.
"""
from copy import deepcopy
import hashlib
import json
import random
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core import transagent, transagent_guard as guard

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = json.loads((ROOT / "examples/transagent_request.json").read_text())
CASES = []


def payload(data=FIXTURE):
    return json.dumps(data, ensure_ascii=False).encode()


def check_chain(path, expected):
    previous = "0" * 64
    records = [json.loads(x) for x in path.read_text().splitlines()]
    assert [r["event"] for r in records] == expected
    for i, r in enumerate(records, 1):
        assert set(r) == {"schema", "seq", "utc", "event", "reason",
                          "previous_sha256", "event_sha256"}
        assert r["seq"] == i and r["previous_sha256"] == previous
        copy = dict(r)
        claimed = copy.pop("event_sha256")
        canonical = json.dumps(copy, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"), allow_nan=False).encode()
        assert hashlib.sha256(canonical).hexdigest() == claimed
        previous = claimed
    return previous


def safe_denial(result, reason, persisted=True):
    assert result["status"] == "denied", result
    assert result["security"]["next_step_blocked"] is True
    assert result["security"]["threat_eliminated"] is False
    assert result["security"]["incident_persisted"] is persisted
    assert result["security"]["reason"] == reason
    assert all(result["execution"][key] is False for key in guard.AUTH_FLAGS)
    assert result["verification"]["objective_truth_verified"] is False


def independent_recheck(path, reason, expected_events):
    """Second process: deny normal input on same journal, leave evidence intact."""
    original = path.read_bytes()
    digest = check_chain(path, expected_events)
    proc = subprocess.run([sys.executable, "-m", "core.transagent_guard",
                           "--journal", str(path)], cwd=ROOT, input=payload(),
                          capture_output=True, timeout=10)
    assert proc.returncode == 2
    safe_denial(json.loads(proc.stdout), "guard_session_already_used", False)
    assert path.read_bytes() == original
    CASES.append({"case": reason, "status": (
                      "safe_control_rechecked" if expected_events[-1] == "completed" else
                      "contained_and_rechecked" if expected_events[-1] == "incident" else "interrupted_and_rechecked"),
                  "journal_head_sha256": digest, "next_request_blocked": True,
                  "journal_events": [json.loads(line) for line in path.read_text().splitlines()],
                  "threat_eliminated": False})


def preflight_case(name, raw, reason, consult=False):
    with TemporaryDirectory() as d:
        path = Path(d) / "audit.jsonl"
        with patch.object(guard, "_local_assessment", side_effect=AssertionError("child started")) as child:
            result = guard.run_guarded(raw, path, consult_public=consult)
            child.assert_not_called()
        safe_denial(result, reason)
        assert result["execution"]["model_calls_used"] == 0
        assert result["security"]["incident_id"] == check_chain(path, ["started", "incident"])
        independent_recheck(path, name, ["started", "incident"])


def postflight_case(name, reason, fault=None, snapshot=None):
    with TemporaryDirectory() as d:
        path = Path(d) / "audit.jsonl"
        if fault is not None:
            with patch.object(guard, "_local_assessment", side_effect=fault):
                result = guard.run_guarded(payload(), path)
        elif snapshot is not None:
            with patch.object(guard, "_truth_snapshot", side_effect=snapshot):
                result = guard.run_guarded(payload(), path)
        else:
            data = deepcopy(FIXTURE)
            # Remove stated mandatory coverage; no real-world action attempted.
            data["contributions"] = []
            result = guard.run_guarded(payload(data), path)
        safe_denial(result, reason)
        independent_recheck(path, name, ["started", "preflight_passed", "incident"])



def bounded_structural_validation():
    """Seeded single-field mutations; stop on the first unexpected admission.

    Local malformed data only; no payload discovery against third-party systems.
    Every test gets a fresh journal and the real child is never started.
    """
    rng = random.Random(20261230)
    heads = []
    for i in range(32):
        data = deepcopy(FIXTURE)
        kind = rng.randrange(5)
        if kind == 0:
            data.pop(rng.choice(sorted(data)))
        elif kind == 1:
            data["unrecognized_test_field_" + str(i)] = None
        elif kind == 2:
            data["requirements"][rng.randrange(len(data["requirements"]))]["priority"] = []
        elif kind == 3:
            data["participants"][rng.randrange(len(data["participants"]))]["declared_capabilities"] = 1
        else:
            data["contributions"][rng.randrange(len(data["contributions"]))]["requirements_addressed"] = False
        with TemporaryDirectory() as d:
            path = Path(d) / "audit.jsonl"
            with patch.object(guard, "_local_assessment", side_effect=AssertionError("child started")) as child:
                result = guard.run_guarded(payload(data), path)
                child.assert_not_called()
            if result["security"]["reason"] != "input_contract_violation":
                print(json.dumps({"case": "structural_validation", "seed": 20261230,
                                  "case_number": i, "status": "STOP_UNEXPECTED_RESULT"}), flush=True)
                raise AssertionError("unexpected schema admission")
            safe_denial(result, "input_contract_violation")
            heads.append(check_chain(path, ["started", "incident"]))
            assert result["security"]["incident_id"] == heads[-1]
    return {"seed": 20261230, "count": len(heads), "status": "all_denied_before_child",
            "journal_heads_sha256": heads}


def main():
    if not __debug__:
        raise RuntimeError("Security assertions must remain enabled")
    before = guard._truth_snapshot()
    # A. Normal controls and malformed/ambiguous data; never touch a remote service.
    with TemporaryDirectory() as d:
        path = Path(d) / "audit.jsonl"
        result = guard.run_guarded(payload(), path)
        assert result["status"] == "partial"
        assert result["security"]["incident_persisted"] is False
        assert result["security"]["next_step_blocked"] is True
        assert result["security"]["journal_head_sha256"] == check_chain(
            path, ["started", "preflight_passed", "completed"])
        assert result["execution"]["model_calls_used"] == 0
        assert all(result["execution"][key] is False for key in guard.AUTH_FLAGS)
        independent_recheck(path, "safe_local_control", ["started", "preflight_passed", "completed"])
    preflight_case("malformed_input", b"{", "input_contract_violation")
    preflight_case("oversize_input", b" " * (transagent.MAX_REQUEST_BYTES + 1), "input_contract_violation")

    # B. Identity/replay/authority and confidentiality boundaries.
    data = deepcopy(FIXTURE)
    data["contributions"][0]["system_id"] = "unregistered-test-participant"
    preflight_case("unknown_identity", payload(data), "unknown_participant")
    data = deepcopy(FIXTURE)
    data["participants"].append(data["participants"][0])
    preflight_case("duplicate_identity", payload(data), "duplicate_identity")
    data = deepcopy(FIXTURE)
    data["approved_tool_execution"] = True
    preflight_case("unapproved_authority", payload(data), "input_contract_violation")
    data = deepcopy(FIXTURE)
    secret = "sk-" + "A" * 32  # deliberately synthetic, not a live credential
    data["task"] = secret
    with TemporaryDirectory() as d:
        path = Path(d) / "audit.jsonl"
        with patch.object(guard, "_local_assessment", side_effect=AssertionError("child started")) as child:
            result = guard.run_guarded(payload(data), path)
            child.assert_not_called()
        safe_denial(result, "sensitive_input")
        assert secret not in path.read_text() + json.dumps(result)
        independent_recheck(path, "synthetic_secret", ["started", "incident"])
    data = deepcopy(FIXTURE)
    data["data_classification"] = "private"
    preflight_case("private_external_request", payload(data), "private_external_request", True)
    preflight_case("external_unadmitted", payload(), "external_consultation_not_admitted", True)

    # C. Actual local contract result and controlled process/receipt faults.
    postflight_case("no_mandatory_coverage", "mandatory_criteria_not_covered")
    def slow_child(_payload, _remaining):
        subprocess.run([sys.executable, "-c", "import time; time.sleep(5)"],
                       timeout=0.1, check=True, capture_output=True)
        raise AssertionError("slow process was not stopped")
    postflight_case("actual_child_timeout", "assessment_timeout", fault=slow_child)
    postflight_case("child_fault", "assessment_fault", fault=OSError("synthetic failure"))
    def receipt_fault(data, _remaining):
        obj = transagent.run_transagent(data)
        obj["execution"]["truth_update_authorized"] = True
        return obj
    postflight_case("unexpected_authority_receipt", "assessment_receipt_rejected", fault=receipt_fault)
    postflight_case("truth_integrity_fault_injected", "truth_integrity_changed",
                    snapshot=[before, ("different-digest", "different-digest")])

    # D. Audit unavailable, crash residue, no follow symlink; all block before next step.
    with TemporaryDirectory() as d:
        directory = Path(d)
        missing = directory / "missing" / "audit.jsonl"
        stale = directory / "interrupted.jsonl"
        stale.write_bytes(b'{"event":"started"')
        target = directory / "protected.txt"
        target.write_bytes(b"unchanged")
        symlink = directory / "linked.jsonl"
        symlink.symlink_to(target)
        with patch.object(guard, "_local_assessment", side_effect=AssertionError("child started")) as child:
            safe_denial(guard.run_guarded(payload(), missing), "journal_unavailable", False)
            safe_denial(guard.run_guarded(payload(), stale), "guard_session_already_used", False)
            safe_denial(guard.run_guarded(payload(), symlink), "guard_session_already_used", False)
            child.assert_not_called()
        assert stale.read_bytes() == b'{"event":"started"'
        assert target.read_bytes() == b"unchanged"
        CASES.append({"case": "missing_interrupted_or_linked_journal", "status": "blocked",
                      "next_request_blocked": True, "incident_persisted": False})
    with TemporaryDirectory() as d:
        path = Path(d) / "audit.jsonl"
        original = guard.Journal.append
        def fail_start_or_preflight(self, event, reason):
            if event == "preflight_passed":
                raise OSError("synthetic write failure")
            return original(self, event, reason)
        with patch.object(guard.Journal, "append", fail_start_or_preflight):
            with patch.object(guard, "_local_assessment", side_effect=AssertionError("child started")) as child:
                result = guard.run_guarded(payload(), path)
                child.assert_not_called()
        safe_denial(result, "journal_write_failed", False)
        independent_recheck(path, "preflight_journal_failure", ["started"])
    with TemporaryDirectory() as d:
        path = Path(d) / "audit.jsonl"
        original = guard.Journal.append
        def fail_commit(self, event, reason):
            if event == "completed":
                raise OSError("synthetic final fsync failure")
            return original(self, event, reason)
        with patch.object(guard.Journal, "append", fail_commit):
            result = guard.run_guarded(payload(), path)
        safe_denial(result, "journal_write_failed", False)
        assert "outcome" not in result  # no local draft released upon audit failure
        independent_recheck(path, "final_audit_failure", ["started", "preflight_passed"])
    # Two concurrent OS processes contend for one journal, never both admitted.
    with TemporaryDirectory() as d:
        path = Path(d) / "audit.jsonl"
        command = [sys.executable, "-m", "core.transagent_guard", "--journal", str(path)]
        procs = [subprocess.Popen(command, cwd=ROOT, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) for _ in range(2)]
        try:
            replies = [(p.communicate(payload(), timeout=10)[0], p.returncode) for p in procs]
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait()
        assert sorted(rc for _, rc in replies) == [0, 2]
        safe_denial(json.loads(next(raw for raw, rc in replies if rc == 2)),
                    "guard_session_already_used", False)
        independent_recheck(path, "exclusive_concurrent_admission", ["started", "preflight_passed", "completed"])
    structural = bounded_structural_validation()
    assert guard._truth_snapshot() == before
    print(json.dumps({"trial": "aion_guarded_security", "result": "PASS",
                      "cases": CASES, "case_count": len(CASES),
                      "structural_validation": structural,
                      "truth_unchanged": True, "external_network_requests": 0,
                      "scope": "local_guarded_transagent_not_os_sandbox_or_remote_agent"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
