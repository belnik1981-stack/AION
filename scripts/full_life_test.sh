#!/usr/bin/env bash
set -Eeuo pipefail

ROOT="$(git rev-parse --show-toplevel)"
cd "$ROOT"
export PYTHONPATH="$ROOT"

REPORT_DIR="${AION_TEST_REPORT_DIR:-$ROOT/test-reports}"
mkdir -p "$REPORT_DIR"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
REPORT="$REPORT_DIR/life-trial-$STAMP.log"

exec > >(tee "$REPORT") 2>&1

echo "[AION] Full life trial"
echo "[AION] UTC: $(date -u +%FT%TZ)"
echo "[AION] Commit: $(git rev-parse HEAD)"
echo "[AION] Branch: $(git branch --show-current || true)"
python --version

truth_before="$(sha256sum knowledge/truth/truth.json knowledge/truth/system.yaml)"

# Do not allow live provider settings or credentials to leak into offline tests.
(
  for name in "${!AION_@}"; do unset "$name"; done
  unset OPENROUTER_API_KEY OPENAI_API_KEY
echo "[1/4] Compile"
python -m compileall -q core providers memory trials tests tools server.py pipeline_cli.py

echo "[2/4] Offline architecture and safety tests"
for test_file in \
  tests/harness/test_current_architecture.py \
  tests/harness/test_colab_trial.py \
  tests/harness/test_colab_notebook.py \
  tests/harness/test_repository_hygiene.py \
  tests/harness/test_information_cleaning_trial.py \
  tests/harness/test_evidence_objects_v2.py \
  tests/harness/test_evidence_bridge_runtime.py \
  tests/harness/test_multi_model_runtime_regression.py \
  tests/harness/test_role_error_sanitization.py \
  tests/harness/test_provider_resilience.py \
  tests/harness/test_runtime_budget.py \
  tests/harness/test_automation_usage.py \
  tests/harness/test_transagent_runtime.py \
  tests/harness/test_transagent_guard.py \
  tests/harness/test_transagent_sync.py \
  tests/harness/test_crash_safe_storage.py \
  tests/harness/test_session_persistence.py \
  tests/harness/test_stable_runtime_data.py \
  tests/harness/test_episodic_memory_archive.py \
  tests/harness/test_owner_acceptance_launcher.py \
  tests/harness/test_termux_widget_installer.py \
  tests/harness/test_sensitive_data_redaction.py \
  tests/harness/test_claim_registry.py \
  tests/harness/test_commercial_parallel_bridge.py \
  tests/harness/test_free_model_catalog_preflight.py \
  tests/harness/test_live_free_pipeline_trial.py \
  tests/harness/test_live_free_multi_model_trial.py \
  tests/harness/test_cloud_live_acceptance.py \
  tests/harness/test_agents_runtime_adapter.py \
  tests/harness/test_agents_sdk_import_contract.py \
  tests/harness/test_chat_ingestion.py \
  tests/harness/test_verification_pipeline.py \
  tests/harness/test_verification_integrity.py \
  tests/harness/test_evidence_collector.py \
  tests/harness/test_evidence_candidate_bundle.py \
  tests/harness/test_adaptive_learning.py \
  tests/harness/test_trust_quarantine.py \
  tests/harness/test_trust_policy_engine.py \
  tests/harness/test_commercial_dependency_layer.py \
  tests/harness/test_cycle_guard.py \
  tests/harness/test_pipeline_cycle_regression.py \
  tests/harness/test_full_life_test_isolation.py \
  tests/harness/test_server_safety.py \
  tests/harness/test_server_http_smoke.py
do
  echo "[TEST] $test_file"
  python "$test_file"
done

echo "[3/4] Reproducible offline trials"
python -m trials.information_cleaning_v1.run_trial
python -m trials.evidence_objects_v2.run_trial

)

truth_after_offline="$(sha256sum knowledge/truth/truth.json knowledge/truth/system.yaml)"
if [[ "$truth_before" != "$truth_after_offline" ]]; then
  echo "[FAIL] Truth changed during offline tests"
  exit 20
fi
echo "[PASS] Truth unchanged after offline tests"

if [[ "${AION_LIVE_TEST:-0}" != "1" ]]; then
  echo "[SKIP] Live provider test. Set AION_LIVE_TEST=1 to enable it."
  echo "[PASS] OFFLINE LIFE TRIAL"
  echo "[REPORT] $REPORT"
  exit 0
fi

echo "[4/4] Bounded live provider test"
: "${AION_API_KEY:?AION_API_KEY is required for live test}"
export AION_PROVIDER="openai_compatible"
export AION_API_URL="https://openrouter.ai/api/v1"
export AION_FREE_ONLY=1
export AION_TIMEOUT="${AION_TIMEOUT:-30}"
export AION_MAX_TOKENS="${AION_MAX_TOKENS:-1400}"
export AION_REASONING_EFFORT="none"
export AION_EXCLUDE_REASONING=1

# Reuse catalog-validated live drivers; no stale hard-coded model pair.
env -u AION_MODELS python -m tools.live_free_pipeline_trial
python -m tools.live_free_multi_model_trial

truth_after_live="$(sha256sum knowledge/truth/truth.json knowledge/truth/system.yaml)"
if [[ "$truth_before" != "$truth_after_live" ]]; then
  echo "[FAIL] Truth changed during live test"
  exit 21
fi

echo "[PASS] FULL LIFE TRIAL"
echo "[REPORT] $REPORT"
