"""Offline accounting of observed automation runs; not a Plus quota API.

All arithmetic uses integer microseconds and exact rational quota units.
No network, credentials, model calls, or modification of AION runtime.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys

WINDOWS = {"5h": 5 * 3600, "7d": 7 * 86400}
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
MAX_INPUT = 2_000_000
TIMESTAMP = re.compile(
    r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:\d\d)"
)


def _us(value: str) -> int:
    if type(value) is not str or not TIMESTAMP.fullmatch(value):
        raise ValueError("invalid_timestamp")
    delta = datetime.fromisoformat(value.replace("Z", "+00:00")) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def _iso(value: int) -> str:
    return (EPOCH + timedelta(microseconds=value)).isoformat().replace("+00:00", "Z")


def _natural(value: object) -> int:
    if type(value) is not int or value < 0:
        raise ValueError("invalid_quota_number")
    return value


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_json_key")
        result[key] = value
    return result


def _bad_constant(_):
    raise ValueError("invalid_json_constant")


def _ratio(numerator: int, denominator: int = 1) -> str:
    return str(Fraction(numerator, denominator))


def _observations(histories: list, now: int) -> tuple[dict, bool, int]:
    # Retries may reuse a run ID; observed attempt identity includes start.
    # Repeated snapshots of the same attempt are not new executions.
    if type(histories) is not list or not histories:
        raise ValueError("run_history_required")
    attempts = {}
    without_start = set()
    truncated = False
    for snapshot in histories:
        if type(snapshot) is not dict or type(snapshot.get("runs")) is not list:
            raise ValueError("invalid_run_history")
        if type(snapshot.get("has_more")) is not bool:
            raise ValueError("invalid_history_coverage")
        truncated |= snapshot["has_more"]
        for row in snapshot["runs"]:
            if type(row) is not dict:
                raise ValueError("invalid_run_record")
            run_id = row.get("id")
            if type(run_id) is not str or not run_id or len(run_id) > 256:
                raise ValueError("invalid_run_id")
            run_id = hashlib.sha256(run_id.encode("utf-8")).hexdigest()
            if row.get("started_at") is None:
                without_start.add(run_id)
                continue
            start = _us(row["started_at"])
            end = _us(row["completed_at"]) if row.get("completed_at") is not None else None
            if start > now or (end is not None and not start <= end <= now):
                raise ValueError("inconsistent_run_times")
            key = (run_id, start)
            previous = attempts.get(key)
            if previous is not None and end is not None and previous != end:
                raise ValueError("conflicting_completion")
            attempts[key] = previous if previous is not None else end
    return attempts, truncated, without_start


def _merge_ledger(path: Path, attempts: dict, truncated: bool, missing: set, now: int):
    """A private, transactional, per-task ledger; only IDs hashed and timestamps."""
    path = path.expanduser()
    # Require a private directory and regular, owner-only database file.
    # Do not follow the final directory or file if it is a symlink.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    directory = path.parent.lstat()
    if (not stat.S_ISDIR(directory.st_mode) or directory.st_uid != os.getuid()
            or directory.st_mode & 0o077):
        raise ValueError("ledger_directory_not_private")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        f = os.fstat(fd)
        if (not stat.S_ISREG(f.st_mode) or f.st_uid != os.getuid()
                or f.st_mode & 0o077 or f.st_nlink != 1):
            raise ValueError("ledger_file_not_private")
    finally:
        os.close(fd)
    conn = sqlite3.connect(path, timeout=5, isolation_level=None)
    try:
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("CREATE TABLE IF NOT EXISTS attempts (id TEXT, start INTEGER, end INTEGER, PRIMARY KEY(id,start))")
        conn.execute("CREATE TABLE IF NOT EXISTS missing (id TEXT PRIMARY KEY)")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (flag INTEGER NOT NULL)")
        for (key, start), end in attempts.items():
            previous = conn.execute("SELECT end FROM attempts WHERE id=? AND start=?", (key, start)).fetchone()
            if previous and previous[0] is not None and end is not None and previous[0] != end:
                raise ValueError("conflicting_completion")
            conn.execute("INSERT INTO attempts VALUES (?,?,?) ON CONFLICT(id,start) DO UPDATE SET end=coalesce(attempts.end,excluded.end)", (key, start, end))
        conn.executemany("INSERT OR IGNORE INTO missing VALUES (?)", ((key,) for key in missing))
        old_flag = conn.execute("SELECT max(flag) FROM meta").fetchone()[0]
        truncated |= bool(old_flag)
        conn.execute("DELETE FROM meta")
        conn.execute("INSERT INTO meta VALUES (?)", (int(truncated),))
        all_attempts = {(key, start): end for key, start, end in conn.execute("SELECT id,start,end FROM attempts")}
        if any(start > now or (end is not None and not start <= end <= now)
               for (_, start), end in all_attempts.items()):
            raise ValueError("ledger_time_conflict")
        all_missing = {row[0] for row in conn.execute("SELECT id FROM missing")}
        conn.execute("COMMIT")
        return all_attempts, truncated, all_missing
    finally:
        # Uncommitted writes roll back on every error.
        conn.close()


def quota_bounds(data: dict | None, now: int) -> dict:
    """Conditional interval calculation, never independent quota attestation."""
    unknown = {
        "status": "unknown", "decision": "platform_gate_only",
        "capacity": None, "used_bounds": None, "remaining_bounds": None,
        "midpoint_used": None, "max_absolute_error": None,
        "max_error_percentage_points": None, "admissible_error": None,
    }
    if data is None:
        return unknown
    if type(data) is not dict:
        raise ValueError("invalid_quota_evidence")
    # A caller may supply authoritative current account-wide bounds.
    # The calculator cannot authenticate them; a declaration is NOT proof.
    if (data.get("verified_account_wide_bounds") is not True
            or data.get("as_of") is None or _us(data["as_of"]) != now):
        return unknown
    required = ("capacity", "used_lower", "used_upper")
    if any(data.get(key) is None for key in required):
        return unknown
    capacity, lo, hi = (_natural(data[key]) for key in required)
    if not capacity or not lo <= hi <= capacity:
        raise ValueError("inconsistent_quota_bounds")
    out = {
        **unknown,
        "status": "conditional_on_verified_input",
        "capacity": capacity, "used_bounds": [lo, hi],
        "remaining_bounds": [capacity - hi, capacity - lo],
        "midpoint_used": _ratio(lo + hi, 2),
        "max_absolute_error": _ratio(hi - lo, 2),
        "max_error_percentage_points": _ratio(50 * (hi - lo), capacity),
    }
    # Missing action cost is not a zero-cost action.
    if data.get("next_upper") is None:
        return out
    cost = _natural(data["next_upper"])
    reserve = _natural(data.get("reserve", 0))
    # Measure in twice the unit to avoid rounding half-integers.
    allowed_twice = 2 * (capacity - cost - reserve) - lo - hi
    out["next_upper"] = cost
    out["reserve"] = reserve
    out["admissible_error"] = _ratio(allowed_twice, 2) if allowed_twice >= 0 else None
    out["decision"] = ("within_bound" if hi + cost + reserve <= capacity
                       else "pause_dependent")
    return out


def report(payload: dict, ledger: Path | None = None) -> dict:
    """Aggregate complete recorded intervals with half-open UTC windows."""
    if type(payload) is not dict:
        raise ValueError("invalid_input")
    now = _us(payload.get("as_of"))
    histories = payload.get("histories")
    if histories is None:
        histories = [payload.get("run_history")]
    attempts, truncated, missing = _observations(histories, now)
    quota = payload.get("quota", {})
    if type(quota) is not dict or set(quota) - WINDOWS.keys():
        raise ValueError("invalid_quota_windows")

    quota_results = {label: quota_bounds(quota.get(label), now) for label in WINDOWS}
    if ledger is not None:
        attempts, truncated, missing = _merge_ledger(ledger, attempts, truncated, missing, now)
    output = {
        "as_of": _iso(now),
        "source": "recorded_automation_run_snapshots",
        "history_has_more": truncated,
        "ids_without_start": len(missing - {key[0] for key in attempts}),
        # A paginated history cannot certify account-wide usage or all retries.
        "coverage": "observed_records_only",
        "windows": {},
    }
    for label, seconds in WINDOWS.items():
        lower = now - seconds * 1_000_000
        starts = {key for key in attempts if lower <= key[1] < now}
        completed_us = 0
        unfinished = 0
        for (_, start), end in attempts.items():
            if end is None:
                # A missing completion is not proof that a worker is running.
                unfinished += start < now
            else:
                completed_us += max(0, min(end, now) - max(start, lower))
        output["windows"][label] = {
            "start_inclusive": _iso(lower), "end_exclusive": _iso(now),
            "recorded_distinct_run_ids_started": len({key[0] for key in starts}),
            "recorded_attempts_started": len(starts),
            "recorded_completed_attempt_time_microseconds": completed_us,
            "recorded_attempts_without_completion_before_end": unfinished,
            "recorded_arithmetic_error_microseconds": 0,
            "actual_total_run_time_error_bound": None,
            "plus": quota_results[label],
        }
    decisions = [w["plus"]["decision"] for w in output["windows"].values()]
    output["dependent_step"] = (
        "pause_dependent" if "pause_dependent" in decisions else
        "within_both_input_bounds" if all(d == "within_bound" for d in decisions)
        else "platform_gate_only"
    )
    output["independent_step"] = "unchanged_subject_to_own_limits"
    return output


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, help="private SQLite DB for this automation only")
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("input_too_large")
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                           parse_constant=_bad_constant)
        print(json.dumps(report(value, args.ledger), ensure_ascii=False, sort_keys=True))
        return 0
    except (ValueError, TypeError, OverflowError, RecursionError, OSError, sqlite3.Error):
        # Never echo input, run IDs or arbitrary exception details.
        print('{"error":"invalid_observation_or_quota_evidence"}', file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
