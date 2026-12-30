# Cloud live acceptance

This is a separate test runner for the existing fixed public prompt, not a
deployment and not an AI that can modify repository content. It preserves
the Android/Colab acceptance checkpoints. See issue #64.

Owner-only configuration, before enabling live test:

1. Protect `master` in Repository Settings → Branches / Rulesets. Require
   pull requests and all eight existing CI jobs, prohibit force pushes and
   deletions, and do not permit the development agent to bypass those rules.
   Existing job names: `offline-life-trial (3.10)`,
   `offline-life-trial (3.12)`, `agents-sdk-contract`,
   `offline-harness (3.10)`, `offline-harness (3.12)`,
   `public-catalog-contract`, `deterministic-evidence-trial`,
   `deterministic-offline-trial`. Select the GitHub Actions check source.
2. Create the GitHub Actions environment `aion-live` and restrict its
   deployment branches to `master` only. Store a dedicated low-limit
   OpenRouter key as **environment secret** `AION_LIVE_API_KEY`.
   Do not create a repository-level secret with this name. No secret value
   in chat, source, issue, logs, or the command line. The existing local
   AION_API_KEY is not read directly from the phone. If an old repository
   secret was created just for this test, remove it through owner controls
   after confirming it is no longer required by any existing workflow.
3. After the workflow is merged and protection independently confirmed,
   Actions → AION protected cloud live trial → Run workflow on master.
   The same test runs on later relevant changes merged into master. No
   scheduled provider polling, no pull_request or pull_request_target
   trigger, no upload of raw model text or full logs. Inspect the run
   status and allowed diagnostics; a missing key, unsupported environment,
   upstream rate limit, timeout or incomplete test is not PASS.

The workflow's check of a protected master ref cannot by itself prove the
full protection configuration or the secret's scope. Verify both in owner
settings. The token for source checkout is not persisted and has read-only
contents permission. Key is provided only for the test step, not to pip.
The cloud wrapper adds an independent Truth digest check, a 330-second
driver deadline, and no new retries. The existing two-model driver controls
eligibility, preflight and roles. OpenRouter's model availability and quota
remain external conditions. The log exposes no raw provider/model output.

A successful cloud run confirms the existing two-model contract on that
revision. It does not confirm Android behavior, independent training data,
objective truth, or production readiness. To stop cloud live tests disable
this workflow in Actions or remove the environment secret. Do not bypass
the guard or weaken tests to obtain green status.
