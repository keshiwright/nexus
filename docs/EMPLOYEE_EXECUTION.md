# Phase 2A local employee execution

`nexus_lab.employee_execution.EmployeeExecutor` is an opt-in library boundary.
The CLI and pipeline do not use it. Use a mock backend for this phase.

The trusted host constructs one long-lived executor per workspace with an
opaque workspace ID, its dedicated ExecutionBackend and a zero-argument
authority callback. The host must control the backend, workspace mapping,
clock and callback. Request producers may only submit EmployeeRequest data
to execute(). This assumes trusted in-process code.

## Authority contract

The callback returns None to deny, or a Grant from the current authenticated
context. A Grant represents an affirmative, single-attempt decision. The
issuer field records provenance. The host must verify the issuer's identity
and permissions, active assignment, revocation status and any required human
approval before returning it. Never deserialize a caller's grant, copy their
actor into a decision or infer authorship from a prompt.

Bind the decision independently to the complete request, including exact
prompt, profile, effort selection, resume flag and immutable target. Resolve
the target to a verified snapshot or content digest and verify it remains
current. Derive QA authorship from that same revision's trusted history.
QA approval here only requests analysis. It records no workflow decision.
Write and sensitive operations remain disabled even with a grant.

Use short-lived integer Unix timestamps with issued_at inclusive and
expires_at exclusive. Use unique decision IDs. The executor consumes both
the decision ID and (project, task, run, positive attempt number) before
dispatch, including when the backend raises. Retries require fresh decisions
and attempt numbers. No automatic backend retries are requested.

## Session and result

Start with a unique logical session ID and resume=False. Only a successful
result with a valid backend thread ID enables resume=True. The executor
selects the thread internally and checks employee, project, task, action,
target and profile within its fixed read-only workspace. Reserve a new
session after failure. The backend must return canonical, unique thread IDs.
Collisions can only be detected after the backend responds.

execute() returns the ordinary ExecutionResult and ExecutionMetadata.
Use dataclasses.asdict on metadata for scope, attribution, requested policy,
decision, status and usage. Keep prompts and raw results out of event logs.
Role defaults select low or medium. The existing backend interface cannot
enforce model or effort selection. Runtime sandbox enforcement is unverified.

Calls serialize within one executor. State is memory-only. Before integration,
require durable atomic decision consumption, session ownership and attempt
tracking across restarts and processes. Deny unknown resumes and invalidate
outstanding grants when losing state. Authentication, snapshot verification,
quota reservations, event publishing and Hub integration are outside this phase.

For independent QA use a complete Python 3.12+ installation and run
`python -m unittest discover -s tests -v`. Inspect the three untracked
Phase 2A files directly and check that pre-dispatch denials make no backend calls.
