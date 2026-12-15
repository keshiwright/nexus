"""Coordinate a synchronous task and persist its lifecycle."""

from pathlib import Path

from .codex_adapter import CodexAdapter
from .models import ExecutionResult, TaskSpec, TaskStateRecord, TaskStatus
from .state_store import StateStore


class Orchestrator:
    def __init__(self, workspace: Path, executable: str | Path | None = None):
        self.store = StateStore(workspace)
        self.adapter = CodexAdapter(self.store.workspace, executable)

    def run(self, spec: TaskSpec) -> TaskStateRecord:
        record = TaskStateRecord(task_id=spec.task_id, sandbox=spec.sandbox)
        self.store.save(record, create=True)
        record.status = TaskStatus.RUNNING
        self.store.save(record)

        def record_attempt(result: ExecutionResult) -> None:
            record.attempts = result.attempts
            self.store.log_attempt(record.task_id, result)
            self.store.save(record)

        try:
            result = self.adapter.run(spec, on_result=record_attempt)
        except (Exception, KeyboardInterrupt):
            record.status = TaskStatus.FAILED
            record.result = ExecutionResult(
                TaskStatus.FAILED, error="Execution interrupted", attempts=record.attempts
            )
            self.store.save(record)
            raise
        record.status = result.status
        record.attempts = result.attempts
        record.result = result
        self.store.save(record)
        return record
