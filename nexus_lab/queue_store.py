"""Workspace-local workflow records, FIFO task IDs and immutable handoffs."""

import json
import os
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from .models import TaskStatus, timestamp, validate_task_id
from .sanitizer import sanitize_data
from .state_store import _local_path
from .workflow_models import HandoffArtifact, WorkflowRecord, WorkflowStage
from .workspace_lock import _state_guard


def _publish(path: Path, data, *, create: bool = False) -> None:
    """Publish only a complete, redacted JSON document in the destination directory."""
    _local_path(path.parent).mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        mode="w", dir=path.parent, encoding="utf-8", delete_on_close=False
    ) as temp:
        json.dump(sanitize_data(data), temp, indent=2, allow_nan=False)
        temp.write("\n")
        temp.close()
        if create:
            os.link(temp.name, _local_path(path))
        else:
            os.replace(temp.name, _local_path(path))


class QueueStore:
    def __init__(self, workspace: Path):
        self.workspace = Path(workspace).resolve(strict=True)
        if not self.workspace.is_dir():
            raise NotADirectoryError("Workspace must be a directory")
        self._state = self.workspace / ".nexus_state"

    def _directory(self, name: str) -> Path:
        return _local_path(_local_path(self._state) / name)

    def _workflow_path(self, task_id: str) -> Path:
        validate_task_id(task_id)
        return _local_path(self._directory("workflows") / f"{task_id}.json")

    def _save(self, record: WorkflowRecord, path: Path, *, create: bool) -> str:
        data = record.to_dict()
        data["updated_at"] = timestamp()
        # Recheck mutable records before replacing a known-good snapshot.
        WorkflowRecord.from_dict(data)
        _publish(path, data, create=create)
        return data["updated_at"]

    def enqueue(self, record: WorkflowRecord) -> None:
        """Append a new task once. Roll back the new record if queue publication fails."""
        path = self._workflow_path(record.task_id)
        with _state_guard(self._state):
            order = self.list_queue()
            if record.task_id in order:
                raise FileExistsError("Task already queued")
            updated = self._save(record, path, create=True)
            try:
                _publish(self._directory("queue.json"), [*order, record.task_id])
            except OSError:
                path.unlink()
                raise
            record.updated_at = updated

    def save_workflow(self, record: WorkflowRecord) -> None:
        """Save a snapshot without changing queue order."""
        path = self._workflow_path(record.task_id)
        with _state_guard(self._state):
            record.updated_at = self._save(record, path, create=False)

    def load_workflow(self, task_id: str) -> WorkflowRecord:
        path = self._workflow_path(task_id)
        try:
            data = sanitize_data(json.loads(path.read_text(encoding="utf-8")))
            record = WorkflowRecord.from_dict(data)
            if record.task_id != task_id:
                raise ValueError
            return record
        except (ValueError, TypeError):
            raise ValueError(f"Invalid workflow for task {task_id}") from None

    def list_workflows(self) -> list[WorkflowRecord]:
        directory = self._directory("workflows")
        return [self.load_workflow(path.stem) for path in sorted(directory.glob("*.json"))]

    def list_queue(self) -> list[str]:
        """Return task IDs in enqueue order, including finished tasks."""
        path = self._directory("queue.json")
        try:
            order = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(order, list):
                raise ValueError
            for task_id in order:
                validate_task_id(task_id)
            if len(set(order)) != len(order):
                raise ValueError
            return order
        except FileNotFoundError:
            return []
        except (TypeError, ValueError):
            raise ValueError("Invalid workflow queue") from None

    def next_pending(self) -> WorkflowRecord | None:
        """Peek at the first pending nonterminal workflow without claiming it."""
        for task_id in self.list_queue():
            record = self.load_workflow(task_id)
            if record.status == TaskStatus.PENDING and record.stage not in (
                WorkflowStage.COMPLETION, WorkflowStage.FAILURE,
            ):
                return record
        return None

    def save_artifact(self, artifact: HandoffArtifact) -> Path:
        validate_task_id(artifact.task_id)
        validate_task_id(artifact.artifact_id)
        directory = _local_path(self._directory("artifacts") / artifact.task_id)
        path = _local_path(directory / f"{artifact.artifact_id}.json")
        _publish(path, asdict(artifact), create=True)
        return path
