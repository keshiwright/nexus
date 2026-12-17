# Phase 1 organization and policy

`nexus_lab.organization.REGISTRY` is a read-only index of six employees and
ten deterministic workers. The source records persist across process starts.
`build_registry()` accepts only the fixed roster, in any order, and raises
`ValueError` for invalid records or duplicate IDs. Employee IDs are independent
of the shared GPT-6.3 Astra profile and Codex backend. Display names are labels.
Resolve instructions and capabilities through `ROLES[employee.role]`.
Future sessions must be isolated by employee ID, project and task.

## Checking a proposal

```python
from nexus_lab.policy import Approval, Scope, authorize_employee, authorize_worker

change = Scope("dev-001", "lab", "task-7", "implement", "change-42")
assert not authorize_employee(change)
assert authorize_employee(change, approval=Approval(change, approved=True))
review = Scope("qa-001", "lab", "task-7", "approve", "change-42")
assert authorize_employee(review, author="dev-001")
push = Scope("git", "lab", "task-7", "push", "revision-42")
assert not authorize_worker(push, approval=Approval(push, approved=True))
```

Each scope field is an opaque ASCII identifier of 1–128 characters starting
with a letter or digit. Remaining characters may also include dots, underscores
and hyphens. The target identifies a specific resource or immutable change set.
It is never a filesystem path, wildcard or command.

All employees can read. Other permissions follow this table.

| Role | Additional actions | Default / maximum effort |
| --- | --- | --- |
| Project Manager | plan | low / medium |
| Technical Lead | design, review | medium / medium |
| Developer | implement | low / medium |
| QA Reviewer | review, approve | low / medium |
| Security Reviewer | security-review, sensitive | medium / medium |
| Technical Writer | document | low / low |

Only QA may approve work by another registered employee. Approval of work
does not grant write access. Workers have exactly one operation each, listed
in `WORKERS`. They cannot pass employee authorization or select a model.

Access defaults to read-only. Implementation, documentation edits and workspace
preparation require an affirmative approval matching all five scope fields.
Push, deployment, sensitive operations and resource budget overrides also
require `product_owner=True`. All other actions are proposals for read-only
work. Paid API requests, missing task IDs and idle inference are denied.
Omitting effort selects the role default. No above-limit override is supported.

## Trust and limitations

These functions validate data only. A trusted caller must authenticate the
actor, author and approval source, verify an active task, classify sensitive
operations, and bind the target to the reviewed changes. Never accept an
agent's own assertion of owner approval. The checks do not verify signatures,
freshness, billing, filesystem scope or actual backend behavior.

`LIMITS` declares two simultaneous AI executions globally and one writer per
project. No slots are reserved. There is no runtime sandbox, session, quota
or concurrency enforcement in this module. Nothing connects these checks to
the existing CLI, pipeline or adapters. No worker or inference is launched.

For independent review run `python -m unittest discover -s tests -v` with a
complete Python 3.12+ installation and inspect all four new files separately.
