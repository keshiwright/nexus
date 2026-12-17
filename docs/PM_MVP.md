# Phase 4 offline PM

## Transition contract

* Validate a complete immutable DAG before planning. Plan each task, then
  wait for a trusted host decision on the whole plan digest. That decision
  explicitly covers only the enumerated mock implementation scopes through
  two corrections. Text and backend messages have no decision authority.
* Schedule approved implementations only after dependencies are accepted.
  Use ResourceManager priority ordering, holds and effort selection.
  Each fresh admission is durable intent. Only its caller may execute.
* Implementation -> local test -> QA approve analysis -> accepted only for
  positive independent QA and passing tests on the same exact revision.
  Rejection or failed tests -> clear evidence and correct, or escalate
  after two corrections. Always consume the QA hold through review.
* Resource denial -> pause that candidate and try other ready work, including
  QA that releases capacity. Recheck on a later scheduler call.
* Serialize scheduling and checkpoint updates with a SQLite write transaction.
  A separate durable ledger survives scheduler rollback. A matching attempt
  without a workflow checkpoint (even if settled) -> freeze project for
  manual reconciliation. Never replay it.

## Local use

Run from the repository root with Python 3.12+. Each command creates an
isolated temporary simulation and prints JSON lines with mock activity
and mock usage. No Hub, subprocess, real tests of project code or files
created by employees. The CLI plays the trusted owner in fixtures only.

    python -m nexus_lab.mock_pm A
    python -m nexus_lab.mock_pm B
    python -m nexus_lab.mock_pm C
    python -m nexus_lab.mock_pm D
    python -m nexus_lab.mock_pm E
    python -m nexus_lab.mock_pm F

A accepts, B corrects once, C escalates, D pauses on budget, E reopens
the database after an ambiguous implementation, F shows a QA reservation
blocking another writer and a dependent waiting for acceptance.

For persistent use, a trusted local Python host can do the following.
Keep both SQLite files together under one trusted private directory shared
by all projects in this mock scheduler. Do not share it with other runners.
Only the host may set budgets, supply a mock script or approve. This API
assumes trusted in-process code and storage, with no authentication service.

    from nexus_lab.mock_pm import MockPM
    from nexus_lab.policy import Scope, Approval

    pm = MockPM(".nexus_state/mock-pm")
    digest = pm.submit("lab", "Greet visitors", [
        dict(id="hello", requirements=["Use greeting"], criteria=["Returns hello"],
             dependencies=[], priority=1, complex=False)
    ], script=["reject", "ok"])
    pm.resources.budget("lab", 40)
    pm.resources.budget("lab", 20, task="hello")
    pending = pm.run("lab")
    assert pending["status"] == "awaiting-owner"
    # Only after the trusted host verifies owner consent to pending["plan"]
    pm.approve("lab", Approval(Scope("owner", "lab", "plan", "approve", digest), True, True))
    result = pm.run("lab")

The plan is the validated owner DAG. Mock planning confirms its tasks.
Revision IDs hash the plan digest, task and cycle. Mock script entries
(ok, reject, fail-test, unknown) apply by cycle to every task, default ok.
They represent synthetic outcomes, never evidence about real software.
Implementation reserves a writer and QA through ResourceManager, then uses
a read-only developer simulation. Local test evaluation is a policy-checked
pure function with no additional employee dispatch. Each employee consumes
two mock units. Development probes precede QA, ordered by prioritize()
within each stage. Dispatch is serial. Events are ordered per project.

Reopen MockPM and call run(project) after raising limits or clearing quota.
On exceptions stop and reopen before scheduling. Outstanding admissions are
recovered as uncertain. Uncertain and escalated projects need human review,
with no automatic reset or reconciliation API. Do not delete individual
state files. Redaction is best effort. Use nonsecret identifiers and text.

## QA handoff

Inspect the three untracked Phase 4 files against d54e1ee. Run
python -m unittest discover -s tests -p test_mock_pm.py and the full suite.
Repeat A-F, verify the resource ledger and challenge plan consent,
review provenance, revision replacement and interruption between ledger
and scheduler commits. Independent approval is pending.

## Corrective cycle 1 invariants

* Resolve both paths once. Require a matching persistent store ID and
  project-to-plan digest index before recovery, state edits or dispatch.
  Never initialize over an unpaired or unidentified database.
* Match the entire mock result and execution metadata to the host grant,
  request, scripted revision verdict and exact typed mock counters.
* Only a fresh successful settlement with matching durable attempt evidence
  permits a checkpoint. Reconcile the complete project history before
  trusting any checkpoint, including terminal acceptance. Any missing,
  unexpected or contradictory attempt freezes the project without replay.

A fresh pair receives a common random ID. Submission records the plan digest
in the ledger in the same attached SQLite transaction as the PM plan.
Unidentified pre-cycle stores require separate manual review. No automatic
migration or repair is attempted. Use a new empty directory for new demos.
The host must protect both files against concurrent replacement, tampering
and restoration of stale copies of the same pair. Identity checks detect
accidental mismatches, and assume trusted local storage.

The PM checks the Resource Manager's current attempt and canonical event
formats, including usage, charge and outstanding QA holds. Changes to those
formats require joint review. On disagreement project status is uncertain,
even if historical acceptance events remain. Storage exceptions propagate.
Reopen before continuing. Run the focused suite and inspect both stores
after simulated interrupted settlement before independent sign-off.

## Corrective cycle 2 invariants

Every PM resource transaction verifies the paired files and project index
on the ledger connection before use, including calls via cached resource
handles. Keep this ledger dedicated to the mock PM. Its report IDs equal
the deterministic run IDs and each run has one attempt. A settlement with
no attributable attempt freezes scheduling across the pair because reports
alone do not identify their project.

Before dispatch, before committing an advanced checkpoint and on recovery,
the scheduler compares ledger evidence and reconstructs expected events
and task state in memory using the deterministic transitions. This check
does not call employees or settle usage. Inconsistent evidence blocks
acceptance and requires manual reconciliation. History scans favor small
local demos. Loss of all independent evidence or coordinated rollback of
both files cannot be detected by this mechanism.
