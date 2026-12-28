"""Cloud-only adapter for the existing fixed-prompt two-model trial.

Do not publish raw provider output, tracebacks, prompts or credentials in
a public GitHub Actions log. No new model requests or automatic retries here.
"""
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TRUTH_PATHS = ("knowledge/truth/truth.json", "knowledge/truth/system.yaml")
TIMEOUT_SECONDS = 330
ROLE_NAMES = ("planner", "analyst", "critic", "synthesizer", "verifier")
SAFE_MARKERS = frozenset({
    "[PASS] MULTI MODEL PIPELINE", "[PASS] Truth unchanged",
    "[FAIL] MULTI MODEL PIPELINE",
    "[FAIL] MULTI RAW PREFLIGHT; role execution not started.",
    "[FAIL] HTTP 429: no further model requests.",
    "[FAIL] Two free models cannot be verified from catalog.",
    "[FAIL] Two finished independent raw answers were not obtained.",
    "[FAIL] Provider credentials absent.",
    "[FAIL] Model independence contract not met.",
    "[FAIL] One initial answer is missing or rejected.",
    "[FAIL] Truth modified during multi-model live test.",
})
# Only these finite diagnostic values, small integers and explicit model IDs
# from the catalog are permitted. Never relay model excerpts or error details.
MODEL = r"[A-Za-z0-9_.-]{1,64}/[A-Za-z0-9_.-]{1,100}:free"
PAIR = re.compile(r"\[PASS\] TWO DISTINCT MODEL IDS: (" + MODEL + r"), (" + MODEL + r")")
RAW_ERROR = re.compile(
    r"\[RAW ERROR\] (" + MODEL + r") "
    r"(rate_limited|http_error|invalid_response|provider_error|response_too_large|"
    r"truncated|invalid_configuration|unexpected_error|invalid_status|"
    r"runtime_deadline_exceeded|runtime_call_limit_exceeded)(?: HTTP ([1-5][0-9]{2}))?\s*"
)
ROLE_RETRY = re.compile(r"\[ROLE RETRY\] (" + "|".join(ROLE_NAMES) + r") after ([1-9][0-9]{0,4}) seconds")
ROLE_FALLBACK = re.compile(r"\[ROLE FALLBACK\] (" + "|".join(ROLE_NAMES) + r") (" + MODEL + r") -> (" + MODEL + r")")
# The role implementation emits these typed codes; free-form DETAIL lines
# remain forbidden. Preserve the reason when a replacement also fails.
ROLE_FAILURE = re.compile(
    r"\[DETAIL\] \[ОШИБКА:(" + "|".join(ROLE_NAMES) + r")\] "
    r"(?:provider_rate_limited(?: scope=(?:upstream_provider|platform|unknown)"
    r"(?: retry_after_seconds=[1-9][0-9]{0,4})?)?"
    r"|provider_http_(?:[1-5][0-9]{2}|unknown)|provider_response_too_large"
    r"|provider_response_truncated|provider_failure|role_execution_failed"
    r"|runtime_deadline_exceeded|runtime_call_limit_exceeded)"
)
STAGE = re.compile(r"\[STAGE\] (" + "|".join(ROLE_NAMES) +
                   r"|raw_multi_model|model_contract|verification_or_rotation|runtime_limits|input_safety|unknown)")
SCOPE = re.compile(r"\[RATE LIMIT SCOPE\] (upstream_provider|platform|unknown)")


def _truth_digest(root):
    return tuple(hashlib.sha256((root / name).read_bytes()).digest() for name in TRUTH_PATHS)


def _public_summary(output, key):
    """Return bounded, allowlisted diagnostics; no free-form content."""
    safe = []
    for line in output.splitlines():
        # An exact credential match is never echoed even in an allowed field.
        if key and key in line:
            continue
        if line in SAFE_MARKERS:
            safe.append(line)
        elif (PAIR.fullmatch(line) or RAW_ERROR.fullmatch(line)
                or ROLE_RETRY.fullmatch(line) or ROLE_FALLBACK.fullmatch(line)
                or ROLE_FAILURE.fullmatch(line) or STAGE.fullmatch(line)
                or SCOPE.fullmatch(line)):
            safe.append(line)
        elif re.fullmatch(r"\[FAIL\] Catalog HTTP [1-5][0-9]{2}", line):
            safe.append(line)
    return safe[:80]


def run(root=ROOT):
    key = os.getenv("AION_API_KEY", "")
    if not key:
        print("[BLOCKED] AION live environment credential is absent.")
        return 2
    # No GitHub credentials, user configuration, inherited model overrides
    # or other provider keys reach the subprocess.
    env = {name: os.environ[name] for name in ("PATH", "HOME", "LANG", "LC_ALL")
           if name in os.environ}
    env.update(AION_API_KEY=key, AION_PROBE_PYTHON=sys.executable,
               AION_FREE_ONLY="1", AION_TIMEOUT="30")
    try:
        before = _truth_digest(root)
    except OSError:
        print("[FAIL] Truth files unavailable before cloud trial.")
        return 3
    try:
        result = subprocess.run(
            ["bash", "scripts/live_two_model_probe.sh"], cwd=root,
            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            timeout=TIMEOUT_SECONDS, check=False, text=True,
            encoding="utf-8", errors="replace",
        )
    except subprocess.TimeoutExpired:
        print("[FAIL] Cloud trial hard timeout; no automatic rerun.")
        return 4
    except OSError:
        print("[FAIL] Live driver could not be started.")
        return 2
    finally:
        try:
            unchanged = _truth_digest(root) == before
        except OSError:
            unchanged = False
        if not unchanged:
            print("[FAIL] Independent cloud Truth integrity check failed.")
            return 3
    summary = _public_summary(result.stdout, key)
    for line in summary:
        print(line)
    print("[PASS] Independent cloud Truth integrity check.")
    if (result.returncode == 0
            and "[PASS] MULTI MODEL PIPELINE" in summary
            and "[PASS] Truth unchanged" in summary
            and any(PAIR.fullmatch(line) for line in summary)):
        print("[PASS] CLOUD LIVE TRIAL (not objective truth verification).")
        return 0
    print("[FAIL] Cloud live trial incomplete; driver exit code:", result.returncode)
    return 1


if __name__ == "__main__":
    raise SystemExit(run())
