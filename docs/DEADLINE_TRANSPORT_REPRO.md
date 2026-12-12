# Deadline transport reproduction — 2026-12-12

Baseline: d61f9e28e8b978bf2bf15864634278a0a201076f. `core/llm.py` checks deadline after provider return; `providers/openai_compatible.py` uses urllib socket timeout for urlopen and read.

Executed isolated loopback TCP experiment with timeout 0.15 s and 0.08 s gaps between header lines and/or body bytes. All responses completed successfully: headers 0.258 s, body 0.241 s, both 0.482 s. No API or credentials used. This reproduces the transport mechanism, not the exact Android session. DNS and connection contribution remain unmeasured.

Next: add regression using controlled loopback transport and enforce total monotonic deadline including DNS, headers and body without leaving unbounded workers or allowing subsequent calls after expiry. Preserve provider error classification and response size limits. No production fix or acceptance claimed.

CI on baseline: no runs returned for pull_request, push or workflow_dispatch. Do not merge without required checks.
