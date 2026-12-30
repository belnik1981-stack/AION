# External-process interoperability trial

Target AION master before the test-only change: `81fe36359dae79b12a95e55e2c49f2bc91702fb6`.

The existing v1 core is unchanged. The trial uses a **test-only, operator-controlled
bridge**, not an autonomous transport installed in AION. No external network endpoint
or API key is required or sent. Three separately launched, deterministic advisers
implement different selection policies without importing AION:

- Python MCP server, real MCP SDK 1.29.0, negotiated protocol and named
  `advise`/`review` tools via stdio.
- Node.js cost adviser, JSON over process stdio.
- Perl speed adviser, JSON::PP over process stdio.

All three compute actual choices from new input, not canned AION replies. The
bridge translates contributions into the unchanged JSON v1 contract and launches
the real AION CLI as its own process. Every adviser receives the returned selected
option, input SHA-256 and execution/verification flags, and independently checks
the result against the synthetic input. Receipt acceptance verifies the round trip
and mandatory test criteria (not independent source authenticity or real-world
task completion). AION does not inherit execution rights. Peer IDs and per-case
nonces bind replies to a known local command in this test; this is not remote
cryptographic identity verification.

## Run

In an isolated Python environment with Node.js and Perl JSON::PP available:

```sh
python -m pip install -r requirements-core.txt mcp==1.29.0
python -m tests.integration.test_transagent_external_exchange
```

The isolated GitHub Actions job uses the same opt-in test and read-only repository
permissions. It needs no provider credentials. Core requirements are unchanged.

## Local observed results

On Python 3.12.16, Node.js 24.24.0, system Perl and MCP 1.29.0:

| Case | Result | External receipt checks |
| --- | --- | --- |
| Distinct cost/speed/balanced proposals | balanced candidate selected; partial | 3/3 |
| No plan satisfies all mandatory criteria | blocked; no selected candidate | 3/3 |
| Changed constraints | revised candidate selected; partial | 3/3 |

18 proposal/review calls. AION's provider call budget is zero. Each CLI invocation
has a timeout; MCP requests use a read timeout. Private test requests and calls
above the test budget are denied by the bridge before dispatch. A forged local
receipt and unknown AION participant are rejected; an actual slow Node process is
terminated by subprocess timeout. Truth stayed byte-identical, and the AION
process used disposable runtime configuration with no state directory created.
No task completion or objective truth is asserted.

## Boundary, residual risks, next criterion

Capability: known local peer processes, public synthetic data, read-only advice
and review. The bridge selects exact commands; peers cannot request a new tool,
external action, policy update or write to AION memory. Test fixtures receive only
the task, correlation value and reduced AION assessment; credential-bearing
environment variables are not inherited. No autonomous discovery.

The trial is not an OS sandbox. Process and output bounds are suitable for these
trusted test programs, not enforcement against arbitrary malicious binaries or
remote services (stdio SDK parses a reply before the bridge checks its size).
Nonce matching is not authentication. Separate GitHub execution reproduces the
test in the cloud but does not establish a federated network of independently
operated remote agents. Such a connection still needs a real accessible agent
endpoint, transport authentication, controlled data release and explicit runtime
authorization; do not enable remote execution or change Truth on the basis of
this result.
