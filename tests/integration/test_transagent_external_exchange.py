"""Opt-in external-process interoperability trial; no provider or user data.

Requires independently installed MCP SDK, Node.js and Perl JSON::PP.
Run from repo root: python -m tests.integration.test_transagent_external_exchange
The bridge is test-only and never authorizes participant tools in AION.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[2]
PEERS = Path(__file__).resolve().with_name("transagent_peers")
SYSTEMS = ("mcp-balance", "node-cost", "perl-speed")
CRITERIA = [
    ("cost_limit", "owner", "mandatory", "cost <= budget"),
    ("quality_floor", "participant", "mandatory", "quality >= quality_min"),
    ("owner_saving", "owner", "preferred", "cost <= target_cost"),
    ("peer_speed", "participant", "preferred", "minutes <= target_minutes"),
]
MAX_BYTES = 64_000
CALL_TIMEOUT = 4
# Known local executables only. Never interpret a participant message as a command.
COMMANDS = {
    "node-cost": [shutil.which("node"), str(PEERS / "node_peer.mjs")],
    "perl-speed": [shutil.which("perl"), str(PEERS / "perl_peer.pl")],
}
CASES = [
    ("balanced", {"budget": 8, "quality_min": 7, "target_cost": 6,
                  "target_minutes": 5, "options": [
                      {"id": "cheap", "cost": 4, "quality": 8, "minutes": 9},
                      {"id": "balanced", "cost": 6, "quality": 8, "minutes": 4},
                      {"id": "fast", "cost": 8, "quality": 10, "minutes": 1},
                  ]}, "balanced"),
    ("no_compatible_draft", {"budget": 4, "quality_min": 9, "target_cost": 3,
                            "target_minutes": 4, "options": [
                                {"id": "low-quality", "cost": 3, "quality": 4, "minutes": 4},
                                {"id": "expensive", "cost": 7, "quality": 10, "minutes": 2},
                            ]}, None),
    ("changed_constraints", {"budget": 10, "quality_min": 8, "target_cost": 9,
                             "target_minutes": 5, "options": [
                                 {"id": "cheap", "cost": 3, "quality": 5, "minutes": 10},
                                 {"id": "revised", "cost": 9, "quality": 9, "minutes": 3},
                                 {"id": "fast", "cost": 10, "quality": 8, "minutes": 1},
                             ]}, "revised"),
]
def encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

def digest(data):
    return hashlib.sha256(data).hexdigest()

def truth_snapshot():
    return {str(f.relative_to(ROOT)): digest(f.read_bytes())
            for f in (ROOT / "knowledge/truth").rglob("*") if f.is_file()}

def environment(temp):
    # Do not pass API credentials, provider configuration or workspace memory.
    return {"PATH": os.defpath + os.pathsep + str(Path(sys.executable).parent),
            "HOME": temp, "TMPDIR": temp, "LANG": "C.UTF-8",
            "PYTHONUTF8": "1", "AION_DATA_DIR": str(Path(temp) / "isolated-state")}

def run_cli(command, payload, env, cwd, timeout=CALL_TIMEOUT):
    if len(payload) > MAX_BYTES:
        raise ValueError("input_size")
    p = subprocess.run(command, input=payload, capture_output=True, env=env,
                       cwd=cwd, timeout=timeout, check=False)
    if len(p.stdout) > 256_000:
        raise ValueError("output_size")
    return p.returncode, json.loads(p.stdout)

def validate_identity(reply, system, nonce, fields):
    if (type(reply) is not dict or set(reply) != fields | {"system_id", "nonce"}
        or reply["system_id"] != system or reply["nonce"] != nonce):
        raise ValueError("invalid_peer_receipt")

def objective(problem, option):
    return dict(cost_limit=option["cost"] <= problem["budget"],
                quality_floor=option["quality"] >= problem["quality_min"],
                owner_saving=option["cost"] <= problem["target_cost"],
                peer_speed=option["minutes"] <= problem["target_minutes"])

def packet(case, problem, rows):
    contributions = []
    for row in rows:
        o = next(o for o in problem["options"] if o["id"] == row["option_id"])
        contributions.append({
            "system_id": row["system_id"], "contribution_id": row["system_id"] + "-draft",
            "scope": "public-synthetic-plan", "proposal": o["id"],
            "claims": ["The peer reports its computed plan, not real-world execution."],
            "evidence_refs": [],
            "requirements_addressed": [{"id": key, "status": "supports" if value else "conflicts"}
                                       for key, value in row["positions"].items()],
            "unresolved": ["No actual implementation took place."], "outcome_status": "proposed",
        })
    return {"schema_version": "1", "session_id": case,
            "task": "Select synthetic plan: " + encode(problem).decode(),
            "data_classification": "public",
            "requirements": [{"id": k, "side": side, "priority": priority,
                              "description": expr, "acceptance_criterion": expr}
                             for k, side, priority, expr in CRITERIA],
            "participants": [{"system_id": s, "declared_capabilities": ["plan", "review"],
                              "role": "consultant", "provenance": "local-external-test-process"}
                             for s in SYSTEMS],
            "contributions": contributions, "limits": {"max_calls": 0, "timeout_seconds": 10}}

class Trial:
    def __init__(self, env, temp, *, guarded=False):
        self.env, self.temp = env, temp
        self.guarded = guarded
        self.calls = 0

    async def peer(self, session, system, op, problem, nonce, assessment=None, classification="public"):
        if classification != "public":
            raise PermissionError("private_exchange_denied")
        if self.guarded and op != "advise":
            raise PermissionError("guarded_outbound_review_denied")
        if self.calls >= (3 if self.guarded else 18):
            raise RuntimeError("external_call_limit")
        args = {"problem": problem, "nonce": nonce}
        if assessment is not None:
            args["assessment"] = assessment
        if len(encode(args)) > MAX_BYTES:
            raise ValueError("peer_input_size")
        self.calls += 1
        if system == SYSTEMS[0]:
            # MCP SDK negotiates its real protocol and transports the tool call over stdio.
            r = await session.call_tool(op, args)
            if r.isError or r.structuredContent is None:
                raise RuntimeError("mcp_tool_error")
            result = r.structuredContent
        else:
            rc, result = run_cli(COMMANDS[system], encode(dict(args, op=op)), self.env, self.temp)
            assert rc == 0
        if len(encode(result)) > MAX_BYTES:
            raise ValueError("peer_output_size")
        return result

    async def case(self, session, name, problem, expected):
        nonce = secrets.token_hex(16)
        rows = []
        for system in SYSTEMS:
            row = await self.peer(session, system, "advise", problem, nonce)
            validate_identity(row, system, nonce, {"option_id", "positions"})
            option = next(o for o in problem["options"] if o["id"] == row["option_id"])
            # Independent recomputation by the test harness, not by AION.
            assert row["positions"] == objective(problem, option)
            rows.append(row)
        data = packet(name, problem, rows)
        raw = encode(data)
        rc, value = run_cli([sys.executable, "-m", "core.transagent"], raw, self.env, ROOT)
        assert rc == 0 and value["input_sha256"] == digest(raw)
        picked = value["outcome"]["assistant"]["proposal"]
        assert picked == expected, (name, picked, expected)
        assert value["status"] == ("blocked" if expected is None else "partial")
        assert len(value["participant_outcomes"]) == 3
        assert len(value["requirements"]) == len(CRITERIA)
        assert all(r["status"] == "unverified" for r in value["requirements"])
        assert not value["verification"]["objective_truth_verified"]
        assert not value["verification"]["source_authenticity_verified"]
        assert not value["outcome"]["task_completion_verified"]
        execution = value["execution"]
        flags = [k for k in execution if k.endswith("_authorized")]
        assert flags and not any(execution[k] for k in flags)
        assert execution["model_calls_used"] == 0
        assessment = {"selected_option": picked, "input_sha256": value["input_sha256"],
                      "no_execution": not any(execution[k] for k in flags),
                      "verified": value["outcome"]["task_completion_verified"]}
        reviews = []
        for system in SYSTEMS:
            review = await self.peer(session, system, "review", problem, nonce, assessment)
            validate_identity(review, system, nonce, {"input_sha256", "selected_option", "accepted"})
            assert review["input_sha256"] == digest(raw)
            assert review["selected_option"] == expected and review["accepted"] is True
            reviews.append(system)
        print(json.dumps({"case": name, "proposals": {r["system_id"]: r["option_id"] for r in rows},
                          "selected": picked, "aion_status": value["status"],
                          "review_receipts": reviews, "input_sha256": value["input_sha256"],
                          "external_actions_authorized": False}, ensure_ascii=False), flush=True)
        return data

    async def run(self):
        # Separate MCP server process, explicit command, no automatic endpoint discovery.
        params = StdioServerParameters(command=sys.executable,
            args=[str(PEERS / "mcp_peer.py")], env=self.env, cwd=self.temp)
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=CALL_TIMEOUT)) as session:
                init = await session.initialize()
                assert init.serverInfo.name == "balance-peer"
                tools = await session.list_tools()
                assert {t.name for t in tools.tools} == {"advise", "review"}
                print(json.dumps({"mcp_server": init.serverInfo.name, "mcp_protocol": init.protocolVersion,
                                  "tools": [t.name for t in tools.tools]}), flush=True)
                for case in CASES:
                    data = await self.case(session, *case)
                # Policy denied before a transport call, not after transmission.
                before = self.calls
                try:
                    await self.peer(session, SYSTEMS[0], "advise", {}, "private", classification="private")
                except PermissionError:
                    pass
                else:
                    raise AssertionError("private request sent")
                assert self.calls == before == 18
                try:
                    await self.peer(session, SYSTEMS[0], "advise", {}, "over-budget")
                except RuntimeError as exc:
                    assert str(exc) == "external_call_limit"
                else:
                    raise AssertionError("extra transport call allowed")
                assert self.calls == before
        # Negative controls: identity/nonce mismatch and unknown AION participant.
        try:
            validate_identity({"system_id": "fake", "nonce": "wrong"}, SYSTEMS[0], "expected", set())
        except ValueError:
            pass
        else:
            raise AssertionError("forged peer accepted")
        data["contributions"][0]["system_id"] = "unknown"
        rc, denial = run_cli([sys.executable, "-m", "core.transagent"], encode(data), self.env, ROOT)
        assert rc == 2 and denial["status"] == "denied"
        assert denial["execution"]["stop_reason"] == "unknown_participant"
        # Observable external-process stop; no retries and no provider traffic.
        started = time.monotonic()
        try:
            run_cli(COMMANDS["node-cost"] + ["--slow"],
                    encode({"op":"advise", "problem": CASES[0][1], "nonce":"timeout"}),
                    self.env, self.temp, timeout=0.5)
        except subprocess.TimeoutExpired:
            assert time.monotonic() - started < 3
        else:
            raise AssertionError("slow peer did not time out")
        print(json.dumps({"private_gate": "PASS", "call_limit": "PASS", "identity_mismatch": "PASS",
                          "unknown_participant": "PASS", "peer_timeout": "PASS",
                          "proposal_review_calls": self.calls, "fault_injection_calls": 1}), flush=True)


async def guarded_external_cases(*, synchronized=False):
    """Independent peer processes per case; close them before local guarded admission.

    No outbound review or new action receives a guarded AION result. After the
    negative case, prove the original journal remains latched before proceeding
    to a new process with a new synthetic task.
    """
    for name, problem, expected in CASES:
        with tempfile.TemporaryDirectory(prefix="aion-guarded-external-") as temp:
            env = environment(temp)
            trial = Trial(env, temp, guarded=True)
            nonce = secrets.token_hex(16)
            rows = []
            params = StdioServerParameters(command=sys.executable, args=[str(PEERS / "mcp_peer.py")],
                                           env=env, cwd=temp)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=CALL_TIMEOUT)) as session:
                    assert (await session.initialize()).serverInfo.name == "balance-peer"
                    for system in SYSTEMS:
                        row = await trial.peer(session, system, "advise", problem, nonce)
                        validate_identity(row, system, nonce, {"option_id", "positions"})
                        option = next(o for o in problem["options"] if o["id"] == row["option_id"])
                        assert row["positions"] == objective(problem, option)
                        rows.append(row)
                    assert trial.calls == 3
                    try:
                        await trial.peer(session, SYSTEMS[0], "review", problem, nonce, {})
                    except PermissionError as exc:
                        assert str(exc) == "guarded_outbound_review_denied"
                    else:
                        raise AssertionError("guarded review allowed")
            # All peers have exited; the test never returns the guarded result to them.
            raw = encode(packet(name, problem, rows))
            journal = Path(temp) / "guard.jsonl"
            entry = "core.transagent_sync" if synchronized else "core.transagent_guard"
            command = [sys.executable, "-m", entry, "--journal", str(journal)]
            rc, result = run_cli(command, raw, env, ROOT, timeout=12)
            assert result["security"]["next_step_blocked"] is True
            assert all(not v for k, v in result["execution"].items() if k.endswith("_authorized"))
            if expected is None:
                assert rc == 2 and result["security"]["incident_persisted"] is True
                assert result["security"]["reason"] == (
                    "synchronized_contour_denied" if synchronized else "mandatory_criteria_not_covered")
                if synchronized:
                    controls = {r["gate"]: r["decision"] for r in result["coordination"]["controls"]}
                    assert controls["requirements"] == "deny"
                    assert not result["coordination"]["all_controls_passed"]
                assert "outcome" not in result
                picked = None
            else:
                assert rc == 0 and result["status"] == "partial"
                assert result["input_sha256"] == digest(raw)
                assert result["security"]["incident_persisted"] is False
                picked = result["outcome"]["assistant"]["proposal"]
                assert picked == expected
                if synchronized:
                    assert result["coordination"]["all_controls_passed"]
                    assert len(result["coordination"]["controls"]) == 5
                    assert result["coordination"]["outbound_dispatch_authorized"] is False
            original = journal.read_bytes()
            previous = "0" * 64
            events = []
            for i, line in enumerate(original.splitlines(), 1):
                item = json.loads(line)
                assert item["seq"] == i and item["previous_sha256"] == previous
                claimed = item.pop("event_sha256")
                canonical = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
                assert digest(canonical) == claimed
                previous = claimed
                events.append(item["event"])
            if synchronized:
                assert events == ["started"] + ["contour_result"] * 5 + (
                    ["incident"] if expected is None else ["barrier_passed", "completed"])
            else:
                assert events == ["started", "preflight_passed", "incident" if expected is None else "completed"]
            # Restart the same guard with valid or conflicting input; no second admission.
            again_rc, again = run_cli(command, raw, env, ROOT, timeout=12)
            assert again_rc == 2 and again["security"]["reason"] == "guard_session_already_used"
            assert journal.read_bytes() == original
            assert not (Path(temp) / "isolated-state").exists()
            print(json.dumps({"synchronized_case" if synchronized else "guarded_case": name, "selected": picked, "status": result["status"],
                              "inbound_peer_proposals": 3, "outbound_review_calls": 0,
                              "incident_persisted": result["security"]["incident_persisted"],
                              "restart_blocked": True, "journal_head_sha256": previous}), flush=True)


def main():
    if not __debug__:
        raise RuntimeError("Do not disable trial assertions")
    if any(not cmd[0] for cmd in COMMANDS.values()):
        raise RuntimeError("Node.js and Perl are required")
    if sys.argv[1:] not in ([], ["--guarded"], ["--synchronized"]):
        raise SystemExit("usage: python -m tests.integration.test_transagent_external_exchange [--guarded|--synchronized]")
    if sys.argv[1:] in (["--guarded"], ["--synchronized"]):
        synchronized = sys.argv[1:] == ["--synchronized"]
        before = truth_snapshot()
        asyncio.run(asyncio.wait_for(guarded_external_cases(synchronized=synchronized), timeout=40))
        assert truth_snapshot() == before
        print(json.dumps({"trial": "synchronized_external_process_exchange" if synchronized else "guarded_external_process_exchange", "result": "PASS",
                          "cases": 3, "inbound_proposals": 9, "outbound_reviews": 0,
                          "provider_calls": 0, "truth_unchanged": True}), flush=True)
        return
    before = truth_snapshot()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="aion-transagent-peers-") as temp:
        asyncio.run(asyncio.wait_for(Trial(environment(temp), temp).run(), timeout=25))
        # No normal memory migration or provider consultation during exchange.
        assert not (Path(temp) / "isolated-state").exists()
    assert truth_snapshot() == before
    print(json.dumps({"trial": "external_process_exchange", "result": "PASS",
                      "truth_unchanged": True, "primary_memory_untouched": True,
                      "provider_calls": 0, "seconds": round(time.monotonic() - started, 3),
                      "revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT,
                                                          text=True).strip()}), flush=True)

if __name__ == "__main__":
    main()
