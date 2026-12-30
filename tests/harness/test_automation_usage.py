import json
from fractions import Fraction
import subprocess
from pathlib import Path
import tempfile
import sys
import unittest

from tools.automation_usage import report, quota_bounds, _us

NOW = "2026-12-30T09:00:00Z"


def run(run_id, start, end):
    return {"id": run_id, "started_at": start, "completed_at": end}


def payload(rows=(), quota=None, more=False):
    return {"as_of": NOW, "run_history": {"runs": list(rows), "has_more": more},
            "quota": quota or {}}


def bound(lo, hi, cost=1, capacity=100, reserve=0, **overrides):
    return dict(verified_account_wide_bounds=True, as_of=NOW, capacity=capacity,
                used_lower=lo, used_upper=hi, next_upper=cost, reserve=reserve,
                **overrides)


class AutomationUsage(unittest.TestCase):
    def test_exact_boundaries_and_overlap(self):
        rows = [run("1", "2026-12-30T03:59:59.999999Z", "2026-12-30T04:00:00.000001Z"),
                run("2", "2026-12-30T04:00:00Z", "2026-12-30T04:00:01.000001Z"),
                run("3", "2026-12-30T09:00:00Z", NOW),
                run("4", "2026-12-23T09:00:00Z", "2026-12-23T09:00:00.000002Z")]
        windows = report(payload(rows))["windows"]
        self.assertEqual(windows["5h"]["recorded_attempts_started"], 1)
        self.assertEqual(windows["5h"]["recorded_completed_attempt_time_microseconds"], 1_000_002)
        self.assertEqual(windows["7d"]["recorded_attempts_started"], 3)
        self.assertEqual(windows["7d"]["recorded_completed_attempt_time_microseconds"], 1_000_005)
        self.assertEqual(windows["5h"]["recorded_arithmetic_error_microseconds"], 0)

    def test_retry_and_duplicate_snapshots(self):
        start = "2026-12-30T08:00:00Z"
        end = "2026-12-30T08:00:01Z"
        old = run("same", start, None)
        new = run("same", start, end)
        retry = run("same", "2026-12-30T08:20:00Z", "2026-12-30T08:20:02Z")
        data = {"as_of": NOW, "histories": [
            {"runs": [old, retry], "has_more": True},
            {"runs": [retry, new, old, new], "has_more": False}]}
        r = report(data)
        self.assertTrue(r["history_has_more"])
        w = r["windows"]["5h"]
        self.assertEqual(w["recorded_distinct_run_ids_started"], 1)
        self.assertEqual(w["recorded_attempts_started"], 2)
        self.assertEqual(w["recorded_completed_attempt_time_microseconds"], 3_000_000)
        self.assertIsNone(w["actual_total_run_time_error_bound"])

    def test_local_ledger_persists_deduplicates_and_rolls_back(self):
        start = "2026-12-30T08:00:00Z"
        end = "2026-12-30T08:00:01Z"
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "usage.db"
            report(payload([run("private-1", start, None)]), db)
            report(payload([run("private-1", start, end)]), db)
            result = report(payload(), db)["windows"]["5h"]
            self.assertEqual(result["recorded_attempts_started"], 1)
            self.assertEqual(result["recorded_completed_attempt_time_microseconds"], 1_000_000)
            self.assertEqual(db.stat().st_mode & 0o777, 0o600)
            self.assertNotIn(b"private-1", db.read_bytes())
            with self.assertRaises(ValueError):
                report(payload([run("new", start, end),
                                run("private-1", start, "2026-12-30T08:00:02Z")]), db)
            self.assertEqual(report(payload(), db)["windows"]["5h"]["recorded_attempts_started"], 1)
            db.chmod(0o644)
            with self.assertRaises(ValueError):
                report(payload(), db)

    def test_unknown_not_zero(self):
        result = report(payload([run("x", "2026-12-30T08:00:00Z", None),
                                 run("y", None, None)], more=True))
        w = result["windows"]["5h"]
        self.assertEqual(w["recorded_attempts_without_completion_before_end"], 1)
        self.assertEqual(result["ids_without_start"], 1)
        self.assertIsNone(w["plus"]["max_absolute_error"])
        self.assertIsNone(w["plus"]["remaining_bounds"])
        self.assertEqual(result["dependent_step"], "platform_gate_only")

    def test_math_exact_fraction_and_threshold(self):
        r = quota_bounds(bound(20, 31, cost=60, capacity=100, reserve=9), _us(NOW))
        self.assertEqual(r["midpoint_used"], "51/2")
        self.assertEqual(r["max_absolute_error"], "11/2")
        self.assertEqual(r["admissible_error"], "11/2")
        self.assertEqual(r["remaining_bounds"], [69, 80])
        self.assertEqual(r["decision"], "within_bound")
        self.assertEqual(quota_bounds(bound(20, 31, cost=61, reserve=9), _us(NOW))["decision"],
                         "pause_dependent")

    def test_three_independent_small_integer_domains_exhaustively(self):
        # Enumerate all possible true values, costs and intervals in three domains.
        # The maximal midpoint error and safety equivalence are exact, not sampled.
        for capacity in (4, 7, 11):
            with self.subTest(capacity=capacity):
                for lo in range(capacity + 1):
                    for hi in range(lo, capacity + 1):
                        for next_upper in range(capacity + 2):
                            q = quota_bounds(bound(lo, hi, next_upper, capacity), _us(NOW))
                            midpoint = Fraction(q["midpoint_used"])
                            error = max(abs(Fraction(u) - midpoint) for u in range(lo, hi + 1))
                            self.assertEqual(Fraction(q["max_absolute_error"]), error)
                            self.assertEqual(Fraction(q["max_error_percentage_points"]),
                                             100 * error / capacity)
                            safe = all(u + next_upper <= capacity for u in range(lo, hi + 1))
                            self.assertEqual(q["decision"] == "within_bound", safe)

    def test_both_windows_and_independent_not_blocked(self):
        data = payload(quota={"5h": bound(2, 4), "7d": bound(99, 100)})
        self.assertEqual(report(data)["dependent_step"], "pause_dependent")
        data["quota"]["7d"] = bound(1, 2)
        self.assertEqual(report(data)["dependent_step"], "within_both_input_bounds")
        data["quota"]["7d"] = None
        self.assertEqual(report(data)["dependent_step"], "platform_gate_only")
        self.assertEqual(report(data)["independent_step"], "unchanged_subject_to_own_limits")

    def test_unverified_stale_missing_quota_not_used(self):
        inputs = [dict(bound(1, 2), verified_account_wide_bounds=False),
                  dict(bound(1, 2), as_of="2026-12-30T08:59:59Z"),
                  dict(bound(1, 2), used_upper=None)]
        for q in inputs:
            self.assertEqual(quota_bounds(q, _us(NOW))["status"], "unknown")
        self.assertEqual(quota_bounds(bound(1, 2, cost=None), _us(NOW))["decision"],
                         "platform_gate_only")

    def test_invalid_input_refused(self):
        for q in (bound(4, 3), bound(True, 3), bound(0, 101), bound(1, 2, reserve=-1)):
            with self.assertRaises(ValueError):
                quota_bounds(q, _us(NOW))
        for rows in ([run("1", "2026-12-30T09:00:01Z", None)],
                     [run("1", "2026-12-30T08:00:00Z", "2026-12-30T07:00:00Z")],
                     [run("1", "2026-12-30T08:00:00Z", "2026-12-30T08:00:01Z"),
                      run("1", "2026-12-30T08:00:00Z", "2026-12-30T08:00:02Z")]):
            with self.assertRaises(ValueError):
                report(payload(rows))
        with self.assertRaises(ValueError):
            _us("2026-12-30T08:00:00.0000001Z")
        with self.assertRaises(ValueError):
            _us("2026-12-30T08:00:00")

    def test_cli_and_no_private_values_in_output(self):
        data = payload([run("private-id", "2026-12-30T10:00:00+02:00",
                            "2026-12-30T10:00:01+02:00")])
        data["run_history"]["runs"][0]["raw_output"] = "private-message"
        cmd = [sys.executable, "-m", "tools.automation_usage"]
        p = subprocess.run(cmd, input=json.dumps(data), text=True, capture_output=True)
        self.assertEqual(p.returncode, 0)
        self.assertNotIn("private-", p.stdout)
        self.assertEqual(json.loads(p.stdout)["windows"]["5h"]["recorded_attempts_started"], 1)
        p = subprocess.run(cmd, input='{"as_of": "secret", "as_of": "again"}',
                           text=True, capture_output=True)
        self.assertEqual(p.returncode, 2)
        self.assertNotIn("secret", p.stderr)


if __name__ == "__main__":
    unittest.main()
