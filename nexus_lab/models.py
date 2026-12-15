"""Validated inputs and JSON-friendly records for one local task."""

import math
import re
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from .sanitizer import sanitize


class Sandbox(StrEnum):
    READ_ONLY = "read-only"
    WORKSPACE_WRITE = "workspace-write"


class TaskStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"


def timestamp() -> str:
    return datetime.now(UTC).isoformat()


def validate_task_id(task_id: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", task_id) or re.fullmatch(
        r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])", task_id
    ) or sanitize(task_id) != task_id:
        raise ValueError("Invalid task ID")


@dataclass(frozen=True)
class TaskSpec:
    prompt: str = field(repr=False)
    task_id: str = field(default_factory=lambda: uuid4().hex)
    sandbox: Sandbox = Sandbox.READ_ONLY
    timeout_seconds: float = 300.0
    max_retries: int = 0
    backoff_seconds: float = 1.0

    def __post_init__(self) -> None:
        validate_task_id(self.task_id)
        if not self.prompt.strip() or "\0" in self.prompt or self.prompt.strip() == "-":
            raise ValueError("Provide a nonempty inline prompt")
        if self.sandbox not in (Sandbox.READ_ONLY, Sandbox.WORKSPACE_WRITE):
            raise ValueError("Unsupported sandbox mode")
        object.__setattr__(self, "sandbox", Sandbox(self.sandbox))
        if not math.isfinite(self.timeout_seconds) or not 0 < self.timeout_seconds <= 86400:
            raise ValueError("Timeout must be positive and at most 86400 seconds")
        if type(self.max_retries) is not int or not 0 <= self.max_retries <= 5:
            raise ValueError("Retries must be an integer from 0 to 5")
        if not math.isfinite(self.backoff_seconds) or not 0 < self.backoff_seconds <= 60:
            raise ValueError("Initial backoff must be positive and at most 60 seconds")


@dataclass(frozen=True)
class CodexEvent:
    type: str
    thread_id: str | None = None
    message: str | None = None
    usage: dict[str, int] | None = None
    error: str | None = None


@dataclass(frozen=True)
class ExecutionResult:
    status: TaskStatus
    exit_code: int | None = None
    message: str = ""
    thread_id: str | None = None
    usage: dict[str, int] = field(default_factory=dict)
    error: str | None = None
    attempts: int = 1


@dataclass
class TaskStateRecord:
    task_id: str
    sandbox: Sandbox
    status: TaskStatus = TaskStatus.PENDING
    attempts: int = 0
    created_at: str = field(default_factory=timestamp)
    updated_at: str = field(default_factory=timestamp)
    result: ExecutionResult | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "TaskStateRecord":
        fields = dict(data)
        fields["status"] = TaskStatus(fields["status"])
        fields["sandbox"] = Sandbox(fields["sandbox"])
        if fields.get("result") is not None:
            result = dict(fields["result"])
            result["status"] = TaskStatus(result["status"])
            fields["result"] = ExecutionResult(**result)
        return cls(**fields)
