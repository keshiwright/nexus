# NEXUS AI Lab

NEXUS runs one Codex task synchronously in the current directory and saves its result locally. The CLI returns JSON so you can inspect a task later or list tasks in the same workspace.

## Requirements

- Python 3.12 or newer. The package and tests use only the Python standard library.
- For `run`, a trusted Codex executable on `PATH` or supplied with `--codex PATH`. On Windows, use a native `codex.exe`. The tests, `status`, and `list` work without Codex.

## CLI

From the repository root, run a task and inspect its record and the workspace summary.

```powershell
python -m nexus_lab run "Summarize the repository layout." --task-id layout-01
python -m nexus_lab status layout-01
python -m nexus_lab list
```

`run` requires an inline prompt. Use a fresh task ID for each run or omit `--task-id` to generate one. `status` returns the full record. `list` shows each task's ID, status, attempt count, and last update time.

Codex defaults to `read-only`. Use `--sandbox workspace-write` only for authorized edits. NEXUS writes local state and attempt logs in either mode. Keep secrets out of prompts and task IDs.

Each attempt defaults to a 300-second timeout with no retries. See `python -m nexus_lab run --help` for timeout, retry, and backoff options.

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
