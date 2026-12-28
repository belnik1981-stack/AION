"""Offline regressions for the protected cloud live wrapper and workflow."""
import contextlib
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

from tools import cloud_live_acceptance as cloud

KEY = "sk-or-v1-" + "fake-test-not-a-real-key"  # synthetic runtime fixture
GOOD = (
    "[PASS] TWO DISTINCT MODEL IDS: foo/one:free, bar/two:free\n"
    "[PASS] MULTI MODEL PIPELINE\n[PASS] Truth unchanged\n"
)
NOISE = "[RAW EXCERPT] " + KEY + "\n::error::INJECTED\n[DETAIL] private data\n"


class CloudTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for relative in cloud.TRUTH_PATHS:
            p = self.root / relative
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("truth")

    def invoke(self, text, code, **env):
        captured = io.StringIO()
        with patch.dict(os.environ, env, clear=True), \
                patch.object(cloud.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], code, text)) as child, contextlib.redirect_stdout(captured):
            rc = cloud.run(self.root)
        return rc, captured.getvalue(), child

    def test_success_only_with_contract_and_no_private_output(self):
        rc, log, child = self.invoke(GOOD + NOISE, 0, AION_API_KEY=KEY,
                                     GITHUB_TOKEN="private", AION_MODELS="paid/model")
        self.assertEqual(rc, 0)
        self.assertIn("CLOUD LIVE TRIAL", log)
        self.assertNotIn(KEY, log)
        self.assertNotIn("INJECTED", log)
        self.assertNotIn("private data", log)
        e = child.call_args.kwargs["env"]
        self.assertEqual(e["AION_FREE_ONLY"], "1")
        self.assertNotIn("GITHUB_TOKEN", e)
        self.assertNotIn("AION_MODELS", e)
        self.assertEqual(child.call_args.kwargs["timeout"], cloud.TIMEOUT_SECONDS)
        self.assertEqual(child.call_count, 1)

    def test_missing_key_no_provider_calls(self):
        rc, log, child = self.invoke(GOOD, 0)
        self.assertEqual(rc, 2)
        self.assertIn("[BLOCKED]", log)
        child.assert_not_called()

    def test_failure_not_false_pass_and_diagnostics(self):
        for output, code in [(GOOD, 1), ("[PASS] Truth unchanged\n", 0),
                             ("[RAW ERROR] foo/one:free rate_limited HTTP 429\n"
                              "[RATE LIMIT SCOPE] upstream_provider\n"
                              "[STAGE] analyst\n" + NOISE, 4)]:
            rc, log, child = self.invoke(output, code, AION_API_KEY=KEY)
            self.assertEqual(rc, 1)
            self.assertNotIn("[PASS] CLOUD LIVE TRIAL", log)
            self.assertNotIn(KEY, log)
            child.assert_called_once()
        self.assertIn("HTTP 429", log)
        self.assertIn("[STAGE] analyst", log)

    def test_role_fallback_diagnostic_is_allowlisted(self):
        good = "[ROLE FALLBACK] analyst foo/one:free -> bar/three:free"
        for bad in (good + " private", "[ROLE FALLBACK] analyst foo/one:free -> paid/model",
                    "[ROLE FALLBACK] analyst " + KEY + " -> bar/three:free"):
            self.assertEqual(cloud._public_summary(good + "\n" + bad, KEY), [good])

    def test_role_failure_reason_does_not_leak_untrusted_detail(self):
        good = [
            "[DETAIL] [ОШИБКА:analyst] provider_rate_limited scope=upstream_provider retry_after_seconds=1",
            "[DETAIL] [ОШИБКА:critic] provider_response_truncated",
            "[DETAIL] [ОШИБКА:planner] provider_http_400",
            "[DETAIL] [ОШИБКА:verifier] runtime_call_limit_exceeded",
            "[DETAIL] [ОШИБКА:synthesizer] provider_rate_limited",
        ]
        bad = [good[0] + " " + KEY, good[1] + " model text",
               "[DETAIL] [ОШИБКА:analyst] arbitrary provider text",
               "[DETAIL] [ОШИБКА:analyst] provider_rate_limited scope=secret",
               "[DETAIL] model output", "[DETAIL] [ОШИБКА:analyst] provider_http_999"]
        self.assertEqual(cloud._public_summary("\n".join(good + bad), KEY), good)

    def test_timeout_no_output_or_repeat(self):
        with patch.dict(os.environ, {"AION_API_KEY": KEY}, clear=True), \
                patch.object(cloud.subprocess, "run", side_effect=subprocess.TimeoutExpired(
                    "driver", 330, output=NOISE)) as child, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cloud.run(self.root), 4)
        child.assert_called_once()
        self.assertNotIn(KEY, out.getvalue())

    def test_truth_mutation_fails_closed(self):
        def change(*args, **kwargs):
            (self.root / cloud.TRUTH_PATHS[0]).write_text("changed")
            return subprocess.CompletedProcess([], 0, GOOD)
        with patch.dict(os.environ, {"AION_API_KEY": KEY}, clear=True), \
                patch.object(cloud.subprocess, "run", side_effect=change), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(cloud.run(self.root), 3)
        self.assertIn("Truth integrity check failed", out.getvalue())

    def test_workflow_no_pr_secret_and_hard_guard(self):
        workflow = yaml.safe_load((cloud.ROOT / ".github/workflows/aion-cloud-live.yml").read_text())
        events = workflow.get("on", workflow.get(True))
        self.assertEqual(set(events), {"workflow_dispatch", "push"})
        self.assertEqual(events["push"]["branches"], ["master"])
        self.assertEqual(workflow["permissions"], {"contents": "read"})
        jobs = workflow["jobs"]
        self.assertEqual(jobs["cloud-live"]["needs"], "protected-ref")
        self.assertEqual(jobs["cloud-live"]["environment"], "aion-live")
        self.assertIn('GITHUB_REF_PROTECTED', jobs["protected-ref"]["steps"][0]["run"])
        steps = jobs["cloud-live"]["steps"]
        self.assertIs(steps[0]["with"]["persist-credentials"], False)
        self.assertNotIn("secrets.", str(steps[:-1]))
        self.assertEqual(steps[-1]["env"], {"AION_API_KEY": "${{ secrets.AION_LIVE_API_KEY }}"})


if __name__ == "__main__":
    unittest.main()
