"""Run a native Codex executable with closed stdin and parse its JSONL output."""

import json
import logging
import os
import re
import shutil
import subprocess
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from .models import CodexEvent, ExecutionResult, TaskSpec, TaskStatus
from .sanitizer import sanitize
from .workflow_models import ExecutionPolicy

_LOG = logging.getLogger(__name__)
_TRANSIENT = re.compile(
    r"(?i)\b(?:429|500|502|503|504|rate limit(?:ed| exceeded)?|too many requests|"
    r"temporar(?:y|ily) unavailable|service unavailable|timed? out|timeout|"
    r"connection (?:reset|refused|aborted|closed)|stream disconnected|"
    r"econnreset|etimedout|try again later)\b"
)


def discover_executable(explicit: str | Path | None = None) -> Path:
    if explicit is not None:
        path = Path(explicit).resolve()
    else:
        found = shutil.which("codex.exe") or shutil.which("codex")
        if not found:
            raise FileNotFoundError("Codex not found on PATH. Supply --codex PATH")
        path = Path(found).resolve()
        if path.suffix.lower() in {".cmd", ".bat", ".ps1"}:
            # npm shims invoke a shell on Windows. Use the packaged binary directly.
            package = path.parent / "node_modules" / "@openai" / "codex"
            binaries = list(package.glob("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe"))
            if len(binaries) == 1:
                path = binaries[0].resolve()
    if path.suffix.lower() in {".cmd", ".bat", ".ps1"} or (
        os.name == "nt" and path.suffix.lower() != ".exe"
    ):
        raise ValueError("Supply a native Codex executable with --codex PATH")
    if not path.is_file() or not os.access(path, os.X_OK):
        raise FileNotFoundError("Codex executable is missing or not executable")
    return path


def parse_jsonl(output: str) -> Iterator[CodexEvent]:
    """Keep only protocol fields needed for the result. Ignore diagnostic noise."""
    for line in output.splitlines():
        try:
            data = json.loads(line)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        kind = data.get("type")
        if kind == "thread.started" and isinstance(data.get("thread_id"), str):
            yield CodexEvent(kind, thread_id=sanitize(data["thread_id"]))
        elif kind == "turn.started":
            yield CodexEvent(kind)
        elif kind == "item.completed":
            item = data.get("item")
            if isinstance(item, dict) and item.get("type") == "agent_message":
                if isinstance(item.get("text"), str):
                    yield CodexEvent(kind, message=sanitize(item["text"]))
        elif kind == "turn.completed":
            usage = data.get("usage")
            counts = {}
            if isinstance(usage, dict):
                counts = {
                    sanitize(key): value for key, value in usage.items()
                    if type(value) is int and value >= 0
                }
            yield CodexEvent(kind, usage=counts)
        elif kind in ("error", "turn.failed"):
            error = data.get("error", data.get("message"))
            if isinstance(error, dict):
                error = error.get("message")
            yield CodexEvent(kind, error=sanitize(error) if isinstance(error, str) else kind)


def _parse_result(stdout: str, stderr: str, code: int, attempt: int) -> ExecutionResult:
    thread_id = error = None
    message = ""
    usage = {}
    completed = False
    for event in parse_jsonl(stdout):
        if event.thread_id is not None:
            thread_id = event.thread_id
        if event.message is not None:
            message = event.message
        if event.type == "turn.completed":
            completed = True
            usage = event.usage or {}
            error = None  # A previous recoverable stream error may have cleared.
        elif event.error:
            error = event.error
            completed = False

    if code or not completed:
        error = error or sanitize(stderr.strip()) or (
            f"Codex exited with code {code}" if code else "Missing turn.completed event"
        )
    return ExecutionResult(
        status=TaskStatus.FAILED if error else TaskStatus.SUCCEEDED,
        exit_code=code, thread_id=thread_id, message=message, usage=usage,
        error=error[:2000] if error else None, attempts=attempt,
    )


@dataclass(frozen=True, kw_only=True)
class _PolicyTask(TaskSpec):
    """Carry the session options through the existing task retry loop."""

    policy: ExecutionPolicy


class CodexAdapter:
    def __init__(self, workspace: Path, executable: str | Path | None = None):
        self.workspace = Path(workspace).resolve(strict=True)
        if not self.workspace.is_dir():
            raise NotADirectoryError("Workspace must be a directory")
        self.executable = executable

    def run_policy(
        self, prompt: str, policy: ExecutionPolicy, *, task_id: str = "policy-run",
        on_result: Callable[[ExecutionResult], None] | None = None,
    ) -> ExecutionResult:
        """Run a new or resumed session using the same controls as a Phase 1 task."""
        if not isinstance(policy, ExecutionPolicy):
            raise ValueError("Expected an execution policy")
        if not isinstance(prompt, str) or not isinstance(task_id, str):
            raise ValueError("Expected a text prompt and task ID")
        thread = policy.resume_thread_id
        if thread is not None and (thread.startswith("-") or not thread.isprintable()):
            raise ValueError("Invalid resume thread ID")
        spec = _PolicyTask(
            prompt=prompt, task_id=task_id, sandbox=policy.sandbox,
            timeout_seconds=policy.timeout_seconds, max_retries=policy.max_retries,
            backoff_seconds=policy.backoff_seconds, policy=policy,
        )
        return self.run(spec, on_result=on_result)

    def _command(self, spec: TaskSpec) -> list[str]:
        command = [str(discover_executable(self.executable)), "exec"]
        policy = spec.policy if isinstance(spec, _PolicyTask) else None
        approve = policy is not None and policy.approve_for_me
        if policy and not policy.ephemeral and policy.resume_thread_id:
            # Approval is an exec option. The resume subcommand only accepts -c
            # for sandbox selection and uses the process working directory.
            if approve:
                command.append("--approve-for-me")
            command.extend(["resume", "--json", "--skip-git-repo-check"])
            if not approve:
                command.extend(["-c", f'sandbox_mode="{spec.sandbox.value}"'])
            return [*command, policy.resume_thread_id, "--", spec.prompt]

        command.append("--json")
        if policy is None or policy.ephemeral:
            command.append("--ephemeral")
        command.append("--skip-git-repo-check")
        command.extend(["--approve-for-me"] if approve else ["--sandbox", spec.sandbox.value])
        return [*command, "--cd", str(self.workspace), "--", spec.prompt]

    def _execute(self, spec: TaskSpec, attempt: int) -> ExecutionResult:
        command = self._command(spec)
        with subprocess.Popen(
            command, cwd=self.workspace, shell=False, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        ) as process:
            try:
                stdout, stderr = process.communicate(timeout=spec.timeout_seconds)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                return ExecutionResult(
                    TaskStatus.TIMED_OUT, error="Codex timed out", attempts=attempt
                )
            except KeyboardInterrupt:
                process.kill()
                raise
            return _parse_result(stdout, stderr, process.returncode, attempt)

    def run(
        self, spec: TaskSpec, *, on_result: Callable[[ExecutionResult], None] | None = None
    ) -> ExecutionResult:
        for attempt in range(1, spec.max_retries + 2):
            try:
                result = self._execute(spec, attempt)
            except (OSError, ValueError) as exc:
                result = ExecutionResult(
                    TaskStatus.FAILED, error=sanitize(str(exc)), attempts=attempt
                )
            _LOG.info(
                "task=%s attempt=%d status=%s exit_code=%s",
                spec.task_id, attempt, result.status, result.exit_code,
            )
            if on_result is not None:
                on_result(result)
            if attempt > spec.max_retries or not _TRANSIENT.search(result.error or ""):
                return result
            time.sleep(min(spec.backoff_seconds * 2 ** (attempt - 1), 60.0))
        raise AssertionError("Unreachable retry state")
