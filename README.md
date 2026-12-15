# NEXUS AI Lab

NEXUS runs individual Codex tasks or queues workflows for implementation, testing, and review. The CLI uses the current directory as the workspace and returns JSON.

## Requirements

- Python 3.12 or newer. The package and tests use only the Python standard library.
- For `run` and Codex stages of `resume`, a trusted Codex executable on `PATH` or supplied with `--codex PATH`. On Windows, use a native `codex.exe`. The tests and all other commands work without Codex.
- For optional branch or worktree isolation, Git and a repository with a commit at `HEAD`.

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
