# Phase 2B Agent Hub foundation

**Employee inference is blocked on Hub v0.2.** The trusted host can construct
`HubAdapter(directory, workspace=..., project=..., port=..., token=...)` from
`nexus_lab.hub_adapter` and supply it to one long-lived
[EmployeeExecutor](EMPLOYEE_EXECUTION.md) per workspace. Use a Path for
the approved directory and opaque IDs for workspace and project. Supply the
trusted Hub launch port and in-memory per-launch secret from the host.
Never put credentials in task data, URLs, logs or saved configuration.
Loopback HTTP does not authenticate the server. The host must verify the
local listener before releasing credentials.

Only expose EmployeeExecutor.execute to request producers. The executor
passes an EmployeePolicy subclass of ExecutionPolicy carrying scope, profile,
workspace, logical session, run, attempt, decision, issuer and resolved effort.
This is trusted in-process context. It provides no independent proof of authority.
Bare run and generic run_policy calls are denied. A policy denial at the backend
consumes the local grant and attempt and closes the logical session. No CLI,
pipeline, default backend or write mode is enabled.

## Contract checked against Agent Hub

Inspected the sibling repository's `server.py` and
`docs/ORCHESTRATION_INTERFACE.md`. The following paths are exercised with
mock HTTP only. There is no runtime switch to waive the effort requirement.

- Direct HTTP to 127.0.0.1 with explicit Host, X-Nexus-Token and POST Origin.
  The current server generates a 43-character URL-safe launch secret.
  No redirects, proxies or automatic retries. Each JSON response is limited
  to 8 MiB. The socket timeout is at most 10 seconds per blocking operation.
- Successful responses must contain exactly the endpoint's top-level fields.
  Session creation and retrieval return only `session`, turn submission returns
  `run_id` and `turn_id`, and cancellation returns `run_id` and `status`.
  A top-level `error` invalidates success. Nested failed-turn errors remain
  valid. Inspect the run after an invalid stop response to determine its state.
- POST /api/sessions expects 201 with a fresh empty Astra session for the
  resolved project directory and gpt-6.3-astra with no variant.
  POST /api/sessions/{id}/turns sends only prompt, read-only permission and
  approved=false. A 202 must identify both run and turn.
- GET /api/sessions/{id} supplies full turn history. Match session, project,
  agent, model, ordered run and turn IDs, permissions and lifecycle. Compare
  every returned prompt against its private in-memory SHA-256 digest. Require
  successful linked history before continuation. Hub persists prompts and
  output. Its API cannot provide ephemeral execution.
- Host-only `adapter.runs` and `lookup(hub_run_id)` correlate acknowledged
  turns to EmployeePolicy in memory. `inspect(hub_run_id)` returns an
  ExecutionResult. `cancel(hub_run_id)` sends an empty object to
  POST /api/runs/{id}/stop and returns the response status. Acknowledgement
  alone cannot authorize cancellation. A validated running turn is required.
  Each stop consumes that verification under the binding lock before HTTP
  dispatch, including on timeout, invalid response or a cancelling acknowledgement.
  Never replay a stop automatically. After an uncertain result, inspect again.
  Only a fresh validated running turn permits another explicit stop.
  Conflicting run IDs or session history in a decoded response quarantine
  the session even if its envelope is invalid. Inspection, cancellation and
  continuation then fail locally for this adapter's lifetime.
- Cancellation maps to FAILED with error cancelled, quota exhaustion to
  FAILED with quota_exhausted and Hub timeout to TIMED_OUT with timeout.
  Unknown counters are absent. Hub's Codex event handler fills missing
  counters with zero and derives a total. Accept only raw counters from
  `codex turn.completed`, including explicitly measured zeros.
  Ignore aggregate totals, cost and free-form error details.

## Blockers before activation

1. The Codex command builder hardcodes Medium. Session and turn requests
   cannot select Low or Medium and responses do not attest effective effort.
   Astra is escalation-only. Require verified policy support and appropriate
   escalation authorization before enabling any inference.
2. Hub has a shared launch credential and no durable employee, logical project,
   grant or attempt binding. Project is a filesystem directory. There is no
   atomic history precondition between inspection and starting a turn.
   Local checks cannot exclude another client or survive a restart.
3. No idempotency key, caller correlation field or atomic replay ledger exists.
   A lost or malformed turn acknowledgement yields ambiguous_execution.
   HTTP 202 must contain exactly run_id and turn_id. Unexpected HTTP
   failures such as 500 yield outcome_unknown even with a quota error.
   Only a correlated failed turn establishes quota exhaustion.
   Never resubmit automatically. A session may remain orphaned.
4. A client deadline does not stop Hub's worker. A polling failure yields
   outcome_unknown. Stop requires a known Hub run ID and is best effort.
   Hub prunes finished runs and does not persist the live run registry.
   The session history can show interrupted after restart. No durable lookup
   by local attempt or safe reconciliation of an unacknowledged POST exists.
   Inspect known runs manually and keep uncertain sessions closed.

## Independent QA

Run `python -m unittest discover -s tests -v` on Python 3.12+.
Review the untracked files directly, including the EmployeePolicy addition
to the pre-existing employee_execution.py. Check that the unpatched effort
gate denies both supported role efforts with no HTTP connection. The test
fixture patches that gate only to exercise the otherwise unreachable wire
contract. Compare mock shapes with Hub source, including raw usage,
session linkage and stop acknowledgements. No live inference is required.
