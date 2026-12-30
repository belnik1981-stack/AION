"""Offline regression for the global deadline, call and model-count limits."""

import os
from unittest.mock import patch

from core import agents, llm, pipeline
from core.runtime_budget import ExecutionBudget, RuntimeLimitError, use_budget
from core.truth import get_execution_limits
from providers.base import (
    ProviderHTTPError,
    ProviderRateLimitError,
    ProviderTruncatedError,
    ProviderResponseTooLargeError,
)


now = [100.0]
budget = ExecutionBudget(timeout_seconds=2, max_calls=2, clock=lambda: now[0])
budget.reserve_call()
budget.reserve_call()
try:
    budget.reserve_call()
except RuntimeLimitError as exc:
    assert exc.code == "runtime_call_limit_exceeded"
else:
    raise AssertionError("A third call must be blocked before provider access")
assert budget.snapshot()["calls_used"] == 2

deadline = ExecutionBudget(timeout_seconds=2, max_calls=2, clock=lambda: now[0])
now[0] = 103.0
try:
    deadline.reserve_call()
except RuntimeLimitError as exc:
    assert exc.code == "runtime_deadline_exceeded"
else:
    raise AssertionError("Expired deadline must block provider access")


created = []


class FakeProvider:
    def ask(self, prompt, max_tokens=None):
        return "safe result"


def fake_create_provider(*, model=None, timeout=None):
    created.append((model, timeout))
    return FakeProvider()


now[0] = 200.0
gateway_budget = ExecutionBudget(timeout_seconds=5, max_calls=1, clock=lambda: now[0])
with patch.object(llm, "create_provider", fake_create_provider):
    with use_budget(gateway_budget):
        assert llm.ask_llm("task", max_tokens=128, model="model-a:free") == "safe result"
        try:
            llm.ask_llm("task", max_tokens=128, model="model-a:free")
        except RuntimeLimitError as exc:
            assert exc.code == "runtime_call_limit_exceeded"
        else:
            raise AssertionError("Gateway must enforce the shared call budget")
assert len(created) == 1
assert created[0][0] == "model-a:free"
assert 0 < created[0][1] <= 5


# The longer Truth deadline applies only to a real multi-model selection.
truth_limits = get_execution_limits()
assert 0 < truth_limits["timeout_seconds"] < truth_limits["multi_model_timeout_seconds"] <= 180
with patch.dict(os.environ, {"AION_MODELS": "", "AION_MODEL": "model-a:free"}, clear=False):
    with patch.object(pipeline, "_run_pipeline_with_budget", return_value={"status": "ok"}):
        single_run = pipeline.run_pipeline("task")
with patch.dict(os.environ, {
    "AION_MODELS": "model-a:free,model-b:free",
}, clear=False):
    with patch.object(pipeline, "_run_pipeline_with_budget", return_value={"status": "ok"}):
        multi_run = pipeline.run_pipeline("task")
assert single_run["runtime_budget"]["timeout_seconds"] == truth_limits["timeout_seconds"]
assert multi_run["runtime_budget"]["timeout_seconds"] == truth_limits["multi_model_timeout_seconds"]


# Five explicit model IDs are rejected before any provider call.
with patch.dict(os.environ, {
    "AION_MODELS": "a:free,b:free,c:free,d:free,e:free",
}, clear=False):
    with patch.object(pipeline, "ask_llm", side_effect=AssertionError("must not call provider")):
        rejected = pipeline.run_pipeline("compare")
assert rejected["status"] == "error", rejected
assert rejected["stage"] == "model_selection", rejected
assert rejected["runtime_budget"]["calls_used"] == 0, rejected


# A malformed configurable call budget fails closed before model selection.
with patch.dict(os.environ, {"AION_MAX_LLM_CALLS": "unbounded"}, clear=False):
    rejected_limit = pipeline.run_pipeline("compare")
assert rejected_limit["status"] == "error", rejected_limit
assert rejected_limit["stage"] == "runtime_limits", rejected_limit


# The pipeline shares one call budget across independent raw answers. The
# second request is blocked, so a one-model result cannot masquerade as a
# successful multi-model comparison.
created.clear()
with patch.dict(os.environ, {
    "AION_MODELS": "model-a:free,model-b:free",
    "AION_MAX_LLM_CALLS": "1",
    "AION_MULTI_TEST_ROUNDS": "1",
}, clear=False):
    with patch.object(llm, "create_provider", fake_create_provider):
        limited = pipeline.run_pipeline("compare independently")
assert limited["status"] == "error", limited
assert limited["stage"] == "raw_multi_model", limited
assert limited["raw_diagnostics"]["model-b:free"]["status"] == "runtime_call_limit_exceeded", limited
assert limited["runtime_budget"]["calls_used"] == 1, limited


# Structured raw diagnostics expose only stable categories and validated HTTP
# status codes, never arbitrary provider exception attributes.
with patch.object(pipeline, "ask_llm", side_effect=ProviderHTTPError("PRIVATE", "hidden")):
    unsafe_status = pipeline._raw_answer_attempt("task", "model-a:free")
assert unsafe_status == {"status": "http_error", "http_status": "unknown"}, unsafe_status

with patch.object(pipeline, "ask_llm", side_effect=ProviderResponseTooLargeError("hidden")):
    too_large = pipeline._raw_answer_attempt("task", "model-a:free")
assert too_large == {"status": "response_too_large"}, too_large

with patch.object(pipeline, "ask_llm", side_effect=ProviderRateLimitError(
    "hidden", scope="upstream_provider", retry_after_seconds=11
)):
    rate_limited = pipeline._raw_answer_attempt("task", "model-a:free")
assert rate_limited == {
    "status": "rate_limited",
    "http_status": 429,
    "rate_limit_scope": "upstream_provider",
    "retry_after_seconds": 11,
}, rate_limited

# Role recovery: one retry only for confirmed upstream with a safe advertised
# delay, within the existing shared time/call budget. No external API calls.
def role_retry_case(effects, timeout=10, max_calls=2, active=True):
    now = [100.0]
    execution = ExecutionBudget(timeout_seconds=timeout, max_calls=max_calls, clock=lambda: now[0])
    calls = []
    sleeps = []
    def fake_provider(prompt, max_tokens, model):
        if active:
            execution.reserve_call()
        calls.append((prompt, max_tokens, model))
        item = effects.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item
    def fake_sleep(seconds):
        sleeps.append(seconds)
        now[0] += seconds
    from contextlib import nullcontext
    with (use_budget(execution) if active else nullcontext()):
        with patch.object(agents, "ask_llm", fake_provider), patch.object(
            agents, "sleep", fake_sleep
        ), patch.dict(os.environ, {"AION_TRUNCATION_RETRY": "1", "AION_PLANNER_TOKENS": "512"}):
            answer = agents.planner("task", model="test:free")
    return answer, calls, sleeps, execution

def upstream(delay=1):
    return ProviderRateLimitError("PRIVATE", scope="upstream_provider", retry_after_seconds=delay)

answer, calls, sleeps, execution = role_retry_case([upstream(), "OK"])
assert answer == "OK" and len(calls) == 2 and calls[0] == calls[1]
assert sleeps == [1] and execution.calls_used == 2
assert execution.snapshot()["role_rate_limit_retries"] == [{"role": "planner", "retry_after_seconds": 1}]

for err, timeout, max_calls, active in (
    (ProviderRateLimitError("PRIVATE", scope="platform", retry_after_seconds=1), 10, 2, True),
    (ProviderRateLimitError("PRIVATE", scope="unknown", retry_after_seconds=1), 10, 2, True),
    (upstream(None), 10, 2, True),
    (upstream(10), 10, 2, True),
    (upstream(), 10, 1, True),
    (upstream(), 10, 2, False),
):
    answer, calls, sleeps, execution = role_retry_case([err], timeout, max_calls, active)
    assert answer.startswith("[ОШИБКА:planner] provider_rate_limited") and "PRIVATE" not in answer
    assert len(calls) == 1 and sleeps == [] and not execution.role_rate_limit_retries

for failures, expected_sleep in (
    ([upstream(), upstream()], [1]),
    ([upstream(), ProviderTruncatedError("length")], [1]),
    ([ProviderTruncatedError("length"), upstream()], []),
):
    answer, calls, sleeps, execution = role_retry_case(failures)
    assert answer.startswith("[ОШИБКА:planner]") and len(calls) == 2
    assert sleeps == expected_sleep

# Actual pipeline role sequence: prepared raw answers and successful Planner
# are not repeated when Analyst is rate-limited and subsequently recovers.
role_calls = []
class RoleProvider:
    def __init__(self, model):
        self.model = model
    def ask(self, prompt, max_tokens=None):
        instruction = prompt.split("\n\nРОЛЬ:\n", 1)[1].split("\n\nРАБОЧИЙ МАТЕРИАЛ:\n", 1)[0]
        role = next(name for name, text in agents.ROLE_INSTRUCTIONS.items() if text == instruction)
        role_calls.append((role, self.model))
        if role == "analyst" and sum(r == "analyst" for r, _ in role_calls) == 1:
            raise upstream()
        return "OK" if role == "verifier" else role + " result"

prepared = {"model-a:free": "Independent A", "model-b:free": "Independent B"}
with patch.dict(os.environ, {
    "AION_MODELS": ",".join(prepared), "AION_EVIDENCE_BUNDLE": "",
    "AION_MULTI_TEST_ROUNDS": "1", "AION_MAX_LLM_CALLS": "8",
}, clear=False):
    with patch.object(llm, "create_provider", side_effect=lambda model=None, timeout=None: RoleProvider(model)), patch.object(
        agents, "sleep", return_value=None
    ), patch.object(pipeline, "add_episodic_event", return_value=None):
        recovered = pipeline.run_pipeline("Compare claims.", initial_raw_answers=prepared)
assert recovered["status"] == "ok", recovered
assert [r for r, _ in role_calls] == ["planner", "analyst", "analyst", "critic", "synthesizer", "verifier"], role_calls
assert recovered["raw_answers"] == prepared and recovered["truth_verified"] is False
assert recovered["runtime_budget"]["calls_used"] == 6
assert recovered["runtime_budget"]["role_rate_limit_retries"] == [{"role": "analyst", "retry_after_seconds": 1}]

# Auto-catalog trial: replace, rather than add to, the existing retry.
# The successful raw outputs are kept, role provenance records the actual
# model and a failure of the replacement never triggers a third call.
prepared = {"alpha/one:free": "Independent A", "beta/two:free": "Independent B"}
alternate = "gamma/three:free"
class AlternateProvider:
    def __init__(self, model):
        self.model = model
    def ask(self, prompt, max_tokens=None):
        instruction = prompt.split("\n\nРОЛЬ:\n", 1)[1].split("\n\nРАБОЧИЙ МАТЕРИАЛ:\n", 1)[0]
        role = next(name for name, text in agents.ROLE_INSTRUCTIONS.items() if text == instruction)
        role_calls.append((role, self.model, prompt, max_tokens))
        if role == failed_role and self.model != alternate:
            raise initial_failure
        if role == failed_role and self.model == alternate and alternate_failure:
            raise alternate_failure
        return "OK" if role == "verifier" else role + " result"

settings = {
    "AION_MODELS": ",".join(prepared), "AION_EVIDENCE_BUNDLE": "",
    "AION_MULTI_TEST_ROUNDS": "1", "AION_MAX_LLM_CALLS": "6",
    "AION_FREE_ONLY": "1", "AION_PROVIDER": "openai_compatible",
    "AION_API_URL": "https://openrouter.ai/api/v1",
}
for failed_role, initial_failure, alternate_failure, expected_status, expected_count in (
    ("analyst", upstream(), None, "ok", 6),
    ("planner", upstream(None), None, "ok", 6),
    ("verifier", upstream(), None, "ok", 6),
    ("analyst", upstream(), upstream(), "error", 3),
    ("analyst", ProviderRateLimitError("PRIVATE", scope="platform", retry_after_seconds=1), None, "error", 2),
    ("analyst", ProviderRateLimitError("PRIVATE", scope="unknown", retry_after_seconds=1), None, "error", 2),
):
    role_calls.clear()
    with patch.dict(os.environ, settings), patch.object(
        llm, "create_provider", side_effect=lambda model=None, timeout=None: AlternateProvider(model)
    ), patch.object(agents, "sleep") as sleep_mock, patch.object(pipeline, "add_episodic_event", return_value=None):
        result = pipeline.run_pipeline("Compare claims.", initial_raw_answers=prepared, role_fallback_model=alternate)
    assert result["status"] == expected_status, result
    assert result["raw_answers"] == prepared and result["truth_verified"] is False
    assert result["runtime_budget"]["calls_used"] == len(role_calls) == expected_count
    sleep_mock.assert_not_called()
    if initial_failure.scope == "upstream_provider":
        calls = [c for c in role_calls if c[0] == failed_role]
        assert len(calls) == 2 and calls[1][1] == alternate and calls[0][2:] == calls[1][2:]
        assert result["runtime_budget"]["role_model_fallbacks"] == [{
            "role": failed_role, "from_model": calls[0][1], "to_model": alternate,
        }]
        if expected_status == "ok":
            assert result["rounds"][0]["role_assignment"][failed_role] == alternate
            assert result["independent_model_count"] == 2
    else:
        assert not result["runtime_budget"]["role_model_fallbacks"]

for invalid in ("beta/another:free", "gamma/paid", "openrouter/free"):
    with patch.dict(os.environ, settings), patch.object(llm, "create_provider") as provider:
        result = pipeline.run_pipeline("Compare claims.", initial_raw_answers=prepared, role_fallback_model=invalid)
    assert result["status"] == "error" and result["stage"] == "model_selection"
    provider.assert_not_called()

print("[PASS] Global runtime deadline, model and LLM-call budgets fail closed")
