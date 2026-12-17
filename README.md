# NEXUS AI Lab

NEXUS runs individual Codex tasks or queues workflows for implementation, testing, and review. The CLI uses the current directory as the workspace and returns JSON.

## Requirements

- Python 3.12 or newer. The package and tests use only the Python standard library.
- For `run` and Codex stages of `resume`, a trusted Codex executable on `PATH` or supplied with `--codex PATH`. On Windows, use a native `codex.exe`. The tests and all other commands work without Codex.
- For optional branch or worktree isolation, Git and a repository with a commit at `HEAD`.

## Offline collaboration dashboard

Run `.\start-dashboard.cmd` from PowerShell and open [NEXUS](http://127.0.0.1:8766/).
Close any older dashboard on port 8765 before using the same projects.
The script uses the bundled local Python runtime when present, then falls back
to Python on PATH. Alternatively run `python -m nexus_lab.dashboard` from the
repository root. Stop with Ctrl+C.

The dashboard opens in Group Chat. Use the project selector to switch between
the lobby and saved projects. Each has Umum, Engineering, Santai and six
employee DMs. Type @ to mention someone, use Balas to reply, and select an
emoji to toggle your reaction. Enter sends and Shift+Enter adds a line.
The first three distinct recognized mentions answer in order. Without
mentions, a reply goes to the quoted employee or the channel host. DMs
stay with their recipient. Employee output never triggers another turn.
Mock replies are deterministic Indonesian simulations.

**Live Conversation is locked.** The installed Codex CLI 0.178.0 reports
ChatGPT authentication. Neither `exec --help`, the feature list nor the
experimental app-server turn and thread schemas established an enforceable
text-only tool policy. Read-only sandboxing still permits commands.
Individual feature flags and output schemas cannot establish that all
tools, hooks, network actions and workspace writes are disabled.

There is no activation switch or live smoke test in this build. Activation
requires implementing and verifying a restricted transport in
`nexus_lab/inference.py`, trusted owner opt-in outside chat, verified Astra
Low effort with Fast and Ultrafast off, and explicit project and room
budgets. No paid fallback or task executor is connected. The HubAdapter
production gate remains unchanged.

Tests inject fake text events to exercise incremental bubble updates,
the latest ten room messages plus a quoted excerpt, and one shared
`conversation.sqlite` ledger under the dashboard root. Each admission
reserves 4096 token units against both budgets. This is a reservation,
not a measured cost. Missing counts display as ? and reported zeros
stay zero. Unknown outcomes hold capacity pending reconciliation.
Demo workflow budgets remain simulated and cannot fund chat.

Try `@Theo /task dependent` in demo F, then ask `Kriterianya apa?`.
Other read-only commands include `/help`, `/plan`, `/status` and `/budget`.
Chat cannot approve, schedule, change budgets or assign tasks.
Messages and reactions persist locally in `.nexus_state/dashboard/chat.sqlite`.
Read markers are per browser. DM separation is for organization only.
Keep secrets out of chat. Timestamps show when messages were recorded,
including milestones imported on first viewing an existing project.

1. Open **Overview** and choose a [demo A–F](docs/PM_MVP.md) or select **New project**.
   Use unique IDs beginning with a letter or digit and up to 63 more letters,
   digits, underscores or hyphens. Enter one requirement or criterion per line.
   Task dependencies refer to IDs in the same submission. The default project
   budget is 100 simulated units with a separate 30-unit limit per task.
2. **Start** runs planning. **Pause** stops between steps. **Single step**
   advances one scheduler call. Review the frozen plan under **Approvals**.
   Approve it explicitly or leave it pending. Start again for implementation and QA.
3. Expand entries in **Event Log** for ordered event data. Check Resources for
   actual ledger charges and QA holds. All work, tests, revisions and usage
   are simulated. No live model or project code runs.

Use one server on a trusted single-owner computer. Any local client with
access to the server can act as owner. Host, origin and per-launch header
checks guard browser mutations. Do not proxy or forward the port.
Each project has an isolated PM and resource ledger under
`.nexus_state/dashboard/`. Keep both SQLite files together. History survives
restart, while automatic stepping stops. Select saved projects in the header.
The dashboard polls full snapshots and suits small local projects. It has
no budget overrides, reconciliation or plan editing. Demo D remains blocked
on budget and E stays frozen after reopening its stores.

## Phase 1 CLI for individual tasks

From the repository root, run a task and inspect its record and the workspace summary.

```powershell
python -m nexus_lab run "Summarize the repository layout." --task-id layout-01
python -m nexus_lab status layout-01
python -m nexus_lab list
```

`run` requires an inline prompt. Use a fresh task ID for each run or omit `--task-id` to generate one. `status` returns the full record. `list` shows each task's ID, status, attempt count, and last update time.

`run` defaults to `read-only`. Use `--sandbox workspace-write` only for authorized edits. NEXUS writes local state and attempt logs in either mode. Keep secrets out of prompts and task IDs.

Each attempt defaults to a 300-second timeout with no retries. See `python -m nexus_lab run --help` for timeout, retry, and backoff options.

## Phase 2 CLI for workflows

Submit a title and description, then start the workflow explicitly. `resume` can edit files and run local tests, so use it only in a trusted workspace with permission to make changes. Requirements and findings are stored locally. Keep secrets out of them.

```powershell
python -m nexus_lab submit "Validate dates" "Reject impossible dates." --task-id dates-01 --criterion "Reject February 30" --criterion "Accept valid leap days"
python -m nexus_lab queue
python -m nexus_lab resume dates-01
python -m nexus_lab inspect dates-01
```

At `review`, inspect the changes and test results. Use `python -m nexus_lab review dates-01 --approve` to accept passing work. To request a fix and run the correction instead, use the following commands.

```powershell
python -m nexus_lab review dates-01 --reject --finding "high:Missing leap year case"
python -m nexus_lab resume dates-01
```

- `submit` generates a UUID4 hex ID unless you supply `--task-id`. Repeat `--criterion` for each check. `--max-iterations` allows 0 to 2 corrections (default 2). Pass `--branch NAME` to `submit` to create and switch to a new branch on first resume. `--worktree` requires `--branch` and keeps the main checkout in place.
- `queue` lists IDs, stages, statuses, correction counts, and update times in submission order, including finished workflows. All other Phase 2 commands return the full workflow record, with the ID under `requirement.task_id`.
- `resume` pauses for review by default. `--auto-approve` skips manual review and applies the QA gate automatically. Codex options default to `--timeout 300 --retries 0 --backoff 1` (times in seconds). Exit code 0 includes pauses for review. A returned `failure` stage gives exit code 1.
- `review` requires exactly one of `--approve` or `--reject`. Repeat `--finding SEVERITY:MESSAGE` as needed. Valid severities are `critical`, `high`, `medium`, `low`, and `info`.
- `python -m nexus_lab cancel dates-01` ends a nonterminal workflow at `failure`. Use `--reason TEXT` to replace the default "Cancelled by user".

## Tests

```powershell
python -m unittest discover -s tests -v
```

## Repository layout

| Path | Purpose |
| --- | --- |
| `nexus_lab/` | CLI, task orchestration, Codex adapter, redaction, and storage |
| `tests/` | Unit tests using temporary workspaces and mocked Codex processes |
| `pyproject.toml` | Python requirements and the `nexus-lab` entry point |
| [AGENTS.md](AGENTS.md) | Engineering rules and security boundaries |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Execution, retries, and local records |
| [docs/WORKFLOW.md](docs/WORKFLOW.md) | Delegation, review, and verification |
| `.nexus_state/`, `logs/` | Git-ignored runtime data created as needed |
