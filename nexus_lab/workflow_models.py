"""Workflow definitions and JSON records for local orchestration."""

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from uuid import uuid4

from .models import Sandbox, TaskStatus, timestamp, validate_task_id


class WorkflowStage(StrEnum):
    PLANNING = "planning"
    IMPLEMENTATION = "implementation"
    TESTING = "testing"
    REVIEW = "review"
    CORRECTION = "correction"
    APPROVAL = "approval"
    COMPLETION = "completion"
    FAILURE = "failure"


ALLOWED_TRANSITIONS = {
    WorkflowStage.PLANNING: {WorkflowStage.IMPLEMENTATION, WorkflowStage.FAILURE},
    WorkflowStage.IMPLEMENTATION: {WorkflowStage.TESTING, WorkflowStage.FAILURE},
    WorkflowStage.TESTING: {WorkflowStage.REVIEW, WorkflowStage.FAILURE},
    WorkflowStage.REVIEW: {
        WorkflowStage.CORRECTION, WorkflowStage.APPROVAL, WorkflowStage.FAILURE,
    },
    WorkflowStage.CORRECTION: {WorkflowStage.TESTING, WorkflowStage.FAILURE},
    WorkflowStage.APPROVAL: {
        WorkflowStage.COMPLETION, WorkflowStage.CORRECTION, WorkflowStage.FAILURE,
    },
    WorkflowStage.COMPLETION: set(),
    WorkflowStage.FAILURE: set(),
}


def validate_transition(current: WorkflowStage, target: WorkflowStage) -> None:
    current, target = WorkflowStage(current), WorkflowStage(target)
    if target not in ALLOWED_TRANSITIONS[current]:
        raise ValueError(f"Invalid workflow transition from {current} to {target}")


class Severity(StrEnum):
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


def _require_text(value: str, name: str) -> None:
    if not isinstance(value, str) or not value.strip() or "\0" in value:
        raise ValueError(f"Invalid {name}")


def validate_iteration_limit(limit: int) -> None:
    if type(limit) is not int or not 0 <= limit <= 2:
        raise ValueError("Maximum corrective iterations must be an integer from 0 to 2")


@dataclass(frozen=True)
class ExecutionPolicy:
    sandbox: Sandbox = Sandbox.READ_ONLY
    approve_for_me: bool = False
    timeout_seconds: float = 300.0
    max_retries: int = 0
    backoff_seconds: float = 1.0
    ephemeral: bool = True
    resume_thread_id: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "sandbox", Sandbox(self.sandbox))
        if type(self.approve_for_me) is not bool or type(self.ephemeral) is not bool:
            raise ValueError("Approval and ephemeral flags must be boolean")
        if self.approve_for_me and self.sandbox != Sandbox.WORKSPACE_WRITE:
            raise ValueError("approve_for_me requires workspace-write")
        if self.resume_thread_id is not None:
            _require_text(self.resume_thread_id, "thread ID")
            if self.ephemeral:
                raise ValueError("Resuming a thread requires ephemeral=False")
        if type(self.max_retries) is not int or not 0 <= self.max_retries <= 5:
            raise ValueError("Retries must be an integer from 0 to 5")
        for name, value, maximum in (
            ("timeout", self.timeout_seconds, 86400),
            ("backoff", self.backoff_seconds, 60),
        ):
            if type(value) not in (float, int) or not 0 < value <= maximum:
                raise ValueError(f"Invalid {name} in seconds")


@dataclass(frozen=True)
class AcceptanceCriterion:
    description: str
    criterion_id: str = field(default_factory=lambda: uuid4().hex)
    met: bool = False

    def __post_init__(self) -> None:
        _require_text(self.description, "criterion description")
        _require_text(self.criterion_id, "criterion ID")
        if type(self.met) is not bool:
            raise ValueError("Criterion status must be boolean")


@dataclass(frozen=True)
class ProductRequirement:
    task_id: str
    title: str
    description: str
    acceptance_criteria: list[AcceptanceCriterion] = field(default_factory=list)
    max_corrective_iterations: int = 2
    branch_name: str | None = None
    use_worktree: bool = False

    def __post_init__(self) -> None:
        validate_task_id(self.task_id)
        _require_text(self.title, "title")
        _require_text(self.description, "description")
        validate_iteration_limit(self.max_corrective_iterations)
        if self.branch_name is not None:
            _require_text(self.branch_name, "branch name")
        if type(self.use_worktree) is not bool:
            raise ValueError("use_worktree must be boolean")
        if not isinstance(self.acceptance_criteria, list) or not all(
            isinstance(item, AcceptanceCriterion) for item in self.acceptance_criteria
        ):
            raise ValueError("Expected a list of acceptance criteria")


@dataclass(frozen=True)
class ReviewFinding:
    severity: Severity
    message: str
    file_path: str | None = None
    line: int | None = None
    suggestion: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "severity", Severity(self.severity))
        _require_text(self.message, "finding message")
        if self.line is not None and (type(self.line) is not int or self.line < 1):
            raise ValueError("Line must be a positive integer")


@dataclass(frozen=True)
class TestRunSummary:
    passed: bool
    command: str = ""
    exit_code: int | None = None
    output: str = ""

    def __post_init__(self) -> None:
        if type(self.passed) is not bool:
            raise ValueError("Test result must be boolean")
        if self.exit_code is not None and type(self.exit_code) is not int:
            raise ValueError("Exit code must be an integer")


@dataclass(frozen=True)
class HandoffArtifact:
    task_id: str
    artifact_id: str = field(default_factory=lambda: uuid4().hex)
    stage: WorkflowStage = WorkflowStage.PLANNING
    summary: str = ""
    payload: dict = field(default_factory=dict)
    created_at: str = field(default_factory=timestamp)

    def __post_init__(self) -> None:
        validate_task_id(self.task_id)
        validate_task_id(self.artifact_id)
        object.__setattr__(self, "stage", WorkflowStage(self.stage))
        if not isinstance(self.payload, dict):
            raise ValueError("Artifact payload must be a dictionary")


@dataclass(frozen=True)
class WorkflowCheckpoint:
    stage: WorkflowStage
    summary: str = ""
    artifact_ids: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=timestamp)

    def __post_init__(self) -> None:
        object.__setattr__(self, "stage", WorkflowStage(self.stage))
        if not isinstance(self.artifact_ids, list):
            raise ValueError("Expected a list of artifact IDs")
        for artifact_id in self.artifact_ids:
            validate_task_id(artifact_id)


@dataclass
class WorkflowRecord:
    requirement: ProductRequirement
    policy: ExecutionPolicy = field(default_factory=ExecutionPolicy)
    stage: WorkflowStage = WorkflowStage.PLANNING
    status: TaskStatus = TaskStatus.PENDING
    corrective_iterations: int = 0
    checkpoints: list[WorkflowCheckpoint] = field(default_factory=list)
    findings: list[ReviewFinding] = field(default_factory=list)
    test_result: TestRunSummary | None = None
    approved: bool | None = None
    created_at: str = field(default_factory=timestamp)
    updated_at: str = field(default_factory=timestamp)

    def __post_init__(self) -> None:
        self.stage = WorkflowStage(self.stage)
        self.status = TaskStatus(self.status)
        if not isinstance(self.requirement, ProductRequirement) or not isinstance(
            self.policy, ExecutionPolicy
        ):
            raise ValueError("Invalid workflow requirement or policy")
        if type(self.corrective_iterations) is not int or not (
            0 <= self.corrective_iterations <= self.requirement.max_corrective_iterations
        ):
            raise ValueError("Invalid corrective iteration count")
        if self.approved is not None and type(self.approved) is not bool:
            raise ValueError("Approval must be boolean or None")
        if self.test_result is not None and not isinstance(self.test_result, TestRunSummary):
            raise ValueError("Invalid test result")
        for items, model in ((self.checkpoints, WorkflowCheckpoint), (self.findings, ReviewFinding)):
            if not isinstance(items, list) or not all(isinstance(item, model) for item in items):
                raise ValueError(f"Expected a list of {model.__name__} records")

    @property
    def task_id(self) -> str:
        return self.requirement.task_id

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "WorkflowRecord":
        """Restore nested dataclasses and enums without modifying the input."""
        def records(values, model):
            if not isinstance(values, list):
                raise ValueError("Expected a list of records")
            return [model(**item) for item in values]

        try:
            fields = data.copy()
            requirement = fields["requirement"].copy()
            requirement["acceptance_criteria"] = records(
                requirement.get("acceptance_criteria", []), AcceptanceCriterion
            )
            fields["requirement"] = ProductRequirement(**requirement)
            fields["policy"] = ExecutionPolicy(**fields.get("policy", {}))
            fields["checkpoints"] = records(fields.get("checkpoints", []), WorkflowCheckpoint)
            fields["findings"] = records(fields.get("findings", []), ReviewFinding)
            if fields.get("test_result") is not None:
                fields["test_result"] = TestRunSummary(**fields["test_result"])
            return cls(**fields)
        except (AttributeError, KeyError, TypeError, ValueError):
            raise ValueError("Invalid workflow record") from None
