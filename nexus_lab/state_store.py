"""Workspace-local JSON records and append-only attempt logs."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .models import ExecutionResult, TaskStateRecord, timestamp, validate_task_id
from .sanitizer import sanitize_data


def _local_path(path: Path) -> Path:
    if path.is_symlink() or path.is_junction() or path.resolve() != path:
        raise ValueError("Runtime paths must stay inside the workspace without links")
    return path


class StateStore:
    def __init__(self, workspace: Path):
        self.workspace = Path(workspace).resolve(strict=True)
        if not self.workspace.is_dir():
            raise NotADirectoryError("Workspace must be a directory")

    def _path(self, task_id: str, *, log: bool = False) -> Path:
        validate_task_id(task_id)
        directory = _local_path(self.workspace / ("logs" if log else ".nexus_state"))
        return _local_path(directory / (task_id + (".jsonl" if log else ".json")))

    def save(self, record: TaskStateRecord, *, create: bool = False) -> None:
        """Publish a complete record. A new task must never replace an existing ID."""
        path = self._path(record.task_id)
        path.parent.mkdir(exist_ok=True)
        record.updated_at = timestamp()
        payload = sanitize_data(record.to_dict())
        with NamedTemporaryFile(
            mode="w", dir=path.parent, encoding="utf-8", delete_on_close=False
        ) as temp:
            json.dump(payload, temp, indent=2)
            temp.write("\n")
            temp.close()
            if create:
                os.link(temp.name, path)
            else:
                os.replace(temp.name, path)

    def load(self, task_id: str) -> TaskStateRecord:
        path = self._path(task_id)
        try:
            data = sanitize_data(json.loads(path.read_text(encoding="utf-8")))
            if not isinstance(data, dict) or data.get("task_id") != task_id:
                raise ValueError("Mismatched task ID")
            return TaskStateRecord.from_dict(data)
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid state for task {task_id}") from exc

    def list_tasks(self) -> list[TaskStateRecord]:
        directory = _local_path(self.workspace / ".nexus_state")
        tasks = []
        for path in sorted(directory.glob("*.json")):
            # The workflow index is an array. A legacy task named "queue" is an object.
            if path.name == "queue.json":
                if isinstance(json.loads(_local_path(path).read_text(encoding="utf-8")), list):
                    continue
            tasks.append(self.load(path.stem))
        return tasks

    def log_attempt(self, task_id: str, result: ExecutionResult) -> None:
        path = self._path(task_id, log=True)
        path.parent.mkdir(exist_ok=True)
        if path.exists() and path.stat().st_nlink > 1:
            raise ValueError("Refusing to append to a hard-linked log")
        entry = {
            "timestamp": timestamp(), "task_id": task_id, "attempt": result.attempts,
            "status": result.status, "exit_code": result.exit_code, "error": result.error,
        }
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(sanitize_data(entry)) + "\n")
