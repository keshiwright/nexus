# Phase 1 architecture

## Task lifecycle

`python -m nexus_lab` enters `cli.py` through `__main__.py`. The CLI uses the current directory as the workspace. `status` and `list` read local records directly through `state_store.py`.

1. For `run`, `models.py` validates the task ID, inline prompt, sandbox, timeout, and retry settings in `TaskSpec`. It also defines events, execution results, and task records.
2. `orchestrator.py` creates a `pending` record, marks it `running`, and calls `codex_adapter.py`. After each attempt, a callback logs the outcome and saves the attempt count.
3. The orchestrator saves the final result as `succeeded`, `failed`, or `timed_out`. If execution raises an exception or keyboard interrupt, it records a failure and re-raises.
4. `cli.py` prints the record as JSON. A completed run returns exit code 0 on success or 1 on failure or timeout. CLI argument, validation, and storage errors return 2. Keyboard interruption returns 130.

## Process launch and Windows stdin

The adapter uses an explicit executable path or searches `PATH` for `codex.exe`, then `codex`. On Windows it requires a native executable. For a discovered npm shell shim, it looks for a single packaged `codex.exe`. It rejects unresolved script shims.

The adapter launches `codex exec --json --ephemeral --skip-git-repo-check` with `shell=False`. It sets both the working directory and `--cd` to the resolved workspace, passes the selected sandbox, and places the prompt after `--` as one argument. With `stdin=subprocess.DEVNULL`, Codex reads immediate EOF even when the Windows parent has closed stdin. The adapter captures stdout and stderr as UTF-8.

## JSONL and retries

After the process exits, the adapter parses stdout one line at a time, skipping malformed JSON and unrelated events. It takes the thread ID from `thread.started`, the last completed `agent_message` from `item.completed`, and nonnegative integer usage counts from `turn.completed`.

Success requires exit code zero and a `turn.completed` event with no subsequent error. A completion clears an earlier `error` or `turn.failed`. On failure, the adapter prefers the event error, then sanitized stderr, then a fallback diagnostic.

The adapter kills and waits for a timed-out process. The timeout defaults to 300 seconds per attempt. Only errors matching transient patterns, such as timeouts, connection resets, HTTP 429, or selected 5xx codes, qualify for retries. `--retries` allows 0 to 5 additional attempts (default 0). The first delay defaults to 1 second (`--backoff`) and doubles on each retry up to 60 seconds. Each retry runs the entire prompt again.

## Local persistence

`state_store.py` validates task IDs and rejects symlinks and junctions in runtime paths.

- `.nexus_state/<task_id>.json` holds the latest record. The store writes a temporary file, uses a hard link to create a new record without overwriting an existing ID, and uses `os.replace` for updates.
- `logs/<task_id>.jsonl` appends a timestamp, task ID, attempt number, status, exit code, and error for each reported attempt. The store refuses to append to a multiply linked file.

`sanitizer.py` applies best-effort redaction to text and structured data before storage and CLI output. The record has no prompt field, but a message or error can echo input. Keep sensitive data out of prompts.
