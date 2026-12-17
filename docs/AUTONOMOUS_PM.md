# NEXUS autonomous project management

Approved architecture. Phase 0 passed for the two requested regression tests. Phase 1 remains unimplemented.

## Phase 0 assurance

On Windows with Python 3.12.10, both tests in Agent Hub's
`tests/test_server.py` under `MultilinePromptStdinTests` passed using the
existing capture CLI. Each turn produced one capture. The tests compare
decoded text and raw UTF-8 bytes, allowing the expected Windows LF-to-CRLF
conversion on stdin. The prompt includes a blank line, quotes, a backslash,
Unicode and a tab. Both tests reject the full prompt and individual
nonblank lines in argv.

The new session checks the OpenCode model. The resumed session first
establishes a CLI session without a prior ID, then verifies that the next
turn passes the stored ID as its final argument.

| Isolated fixture | New session | Resumed session |
| --- | --- | --- |
| Current mock transport | Passed | Passed |
| Original defect simulated with prompt in argv and stdin disabled | Rejected empty stdin | Rejected empty stdin |
| Correct stdin plus prompt in argv | Rejected argv leak | Rejected argv leak |

The negative controls changed only the temporary mock Hub instance's
command builder for the multiline turn. The seed turn stayed unchanged,
so both controls exercised actual resume handling. All four expected
failures came from delivery assertions. Production code stayed unchanged.

**Limits.** The capture CLI exercises the DeepSeek mock path. A regression
confined to the live command builder could escape these tests. They cover
one LF-based prompt, without mixed line endings or a trailing newline.
Human verification supplied the 38 passing tests and live multiline
delivery result. This review did not repeat either check. Separate MiMo
sign-off remains pending.

## Architecture and ownership

Keep the repositories separate and retain Python 3.12+ standard-library
compatibility. Extend AI Lab's Phase 2 `PipelineEngine` to own planning,
scheduling, policy and durable workflow state. Agent Hub owns CLI execution,
sessions, usage and live output.

- **Hy4 High** plans and delegates. **SubQ Max** provides process assurance
  and takes over planning when needed.
- **DeepSeek** implements tasks. **Nemotron** handles bounded junior work.
- **MiMo** independently reviews changes and verifies acceptance.
- **Astra** provides technical leadership through human-approved premium
  escalation only. **Hydrogen** is the reserve architect, launched manually.

## Integration boundaries

1. Extend the existing Hub UI with a Projects view for dependencies, queue,
   assignments, output, quotas, approvals, QA evidence and recovery.
   Expose project actions through authenticated orchestration endpoints.
2. Put `HubAdapter` behind an execution interface alongside `CodexAdapter`.
   Use Hub's authenticated loopback HTTP API for sessions, turns, run
   streams and cancellation. Preserve origin checks and server-controlled
   CLI templates. Keep credentials out of prompts and checkpoints.
3. Extend `workflow_models.py` with structured plans, acceptance criteria,
   dependencies, owners and allowed paths. Reject duplicate IDs, missing
   dependencies, cycles and invalid assignments. Dispatch only after all
   prerequisites pass. Sort by descending priority, submission order,
   then task ID. Retain `workspace_lock.py` and one active task per project.
4. Reuse `QueueStore` snapshots, immutable handoffs and sanitizer. Persist
   dispatch intent before launch, then session, turn, run and attempt IDs
   as available. Checkpoint outcomes. Reconcile interrupted turns with Hub
   history and worktree changes before retrying. Pause ambiguous writes
   for human review to prevent duplicate execution.
5. Reserve quota atomically across projects by provider, account and
   quota pool. Track model usage separately. Treat potentially shared free
   quotas as pooled until verified. Reconcile reported usage, apply pool-wide
   cooldowns on exhaustion and never upgrade automatically.
6. Use linked worktrees from `git_isolation.py`. Default to read-only.
   Require human approval per write turn and for premium or sensitive
   operations, including pushes and deployments. Enforce allowed paths
   outside the model and check the resulting diff. Block writes when
   containment cannot be enforced. Worktrees alone cannot constrain CLI access.
7. Require passing tests, real end-to-end evidence and explicit independent
   MiMo approval before completion. Disable automatic approval. Reuse
   `qa_gate.py` for blocking findings and persist the correction count.
   Allow at most two fixes, each followed by independent re-review.
   Stop and escalate if blockers remain.

## Delivery sequence

| Phase | Exit criterion |
| --- | --- |
| 0. Baseline | Both transport tests pass and detect the original defect. Track separate MiMo sign-off before integration release. |
| 1. Execution | Hub adapter works while existing CLI behavior remains intact. |
| 2. Planning | Invalid plans fail validation and identical inputs produce identical dispatch order. |
| 3. Controls | Shared quota exhaustion pauses affected agents. Unauthorized writes and premium calls are blocked. |
| 4. Recovery and QA | Restart avoids duplicate writes. Independent review enforces the two-cycle limit. |
| 5. Projects UI | Users can monitor, approve, cancel and recover work through Agent Hub. |
| 6. Live acceptance | A real project progresses from requirement through independently verified end-to-end acceptance. |
