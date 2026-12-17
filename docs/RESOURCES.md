# Resource manager and usage ledger

Plan and acceptance invariants

* Reuse scoped employee policy and order ready tasks by priority, submission
  order and task ID. No inference, service tier selection or backend calls.
* Admit and reserve in one transaction. At most two slots globally, one writer
  per project, protected independent QA slot and budget for development.
  Both task and project limits must cover charges and outstanding holds.
* Admitted -> uncertain retains all holds and pauses the project. Restart
  treats outstanding intent as possibly executed. No replay. Verified
  success, failure or cancellation settles either state exactly once,
  releasing execution capacity and accounting for usage atomically.
* Reject conflicting events and invalid measurements without partial writes.
  Exhaustion pauses the shared pool until explicitly cleared.
* Test contention, restart, malformed telemetry, failure transitions,
  escalation and policy ceilings before full regression.

## PM integration

Use one local file under the trusted workspace's .nexus_state directory.
Create its parent first. Call recover() once at exclusive startup before
scheduling. Reconcile its (run, attempt) pairs against external evidence.
Never treat admission history as a command to launch. Only the caller that
received a fresh admit return may proceed through separate execution gates.

    from nexus_lab.resources import Request, ResourceManager, Usage
    from nexus_lab.policy import Scope

    manager = ResourceManager(".nexus_state/resources.sqlite")
    manager.budget("lab", 5000)
    manager.budget("lab", 500, task="t1")
    scope = Scope("pm-001", "lab", "t1", "plan", "v1")
    effort = manager.admit(Request(scope, "session1", "run1", 1, 100))
    manager.checkpoint("run1", 1, "evidence1")
    manager.settle("run1", 1, "event1", "succeeded", Usage("measured", 30, 10))

The trusted PM supplies canonical IDs, ready tasks to prioritize(), complexity,
authenticated approvals, authorship and evidence. Pass scoped write approval
separately via approval=. No signature verification or execution authority
is provided here. Missing budgets fail closed. Paused means no admission.
PermissionError indicates a policy violation. ValueError indicates invalid
or conflicting input. Stop on storage errors and recover before dispatch.
snapshot() returns JSON-safe ledger, current budgets and latest pool report.

* Simple requests default to role effort. Complex or medium-default work
  requires medium. Explicit medium is permitted within role limits.
  High remains impossible under all current caps even with owner consent.
* Use unique event IDs and increasing positive attempt numbers within a run.
  Sessions bind to employee, project and task. Checkpoints replace the
  previous opaque reference. Keep secrets and prompts outside this file.
  Report cumulative counters per attempt, never deltas. Terminal events
  are immutable. Before finalization, merge each counter by maximum.
  A larger subset raises the lower bound of a previously reported parent.
  Raw events retain source and report details. Mixed evidence remains
  estimated until measured counters cover every retained estimate.
  Only a trusted host's complete measured terminal report covering both
  parent bounds and consistent with any reported subsets can release an
  unused hold. No report can retract known consumption. The host must
  authenticate reports before settlement. No historical ledger repair
  is performed. Reconcile pre-fix ledgers against raw events before use.
* Internal units count input plus output, including their cached and
  reasoning subsets exactly once. Partial data charges at least the hold
  and any known lower bound. Unknown consumption keeps the full internal
  charge. Actual overruns are recorded and can block subsequent work,
  including QA, until budgets change. Reservations cannot cap a backend.
* observe(status, observed=..., reset=...) accepts optional nonnegative
  Unix seconds. Unknown does not clear exhaustion. Once timestamped,
  clearance needs a newer available report. Untimed reports otherwise
  rely on trusted delivery order. No expiry inference, provider allowance,
  subscription price or separate account pools. One shared Astra pool.
* An implementation takes both slots until it ends. Success keeps one
  for qa-001 review or approval of the same project, task and target.
  Admission transfers the hold to that attempt, subject to both budgets.
  Failed or cancelled development releases the QA hold. Review retries
  require fresh capacity. This is capacity control only. The PM must
  enforce the independent QA verdict and re-review before completion.
* Each admitted implementation after the initial one counts as a corrective
  cycle for that project and task, including failed or cancelled attempts.
  Starting at cycle 3 pass cycle_approval=Approval(Scope("budget", project,
  task, "override-budget", "cycle-3"), True, True) for the specific cycle.
  Only the trusted host can configure limits or supply owner decisions.
* All decisions use BEGIN IMMEDIATE and short-lived connections. The small
  local ledger scans history on admission. No retention, distributed locking,
  automatic retries, live adapters or modifications to existing runtime paths.

## Independent QA

Apply the patch to a clean f738451 checkout. Run python -m unittest discover
-s tests -p test_resources.py then python -m unittest discover -s tests -v.
Repeat contention from separate processes sharing one file. Kill a fake
runner after admission, check recovery and replay rejection, and challenge
the owner, quota and QA trust boundaries before integration.
