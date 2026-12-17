"""Local, read-only employee dispatch. Only the host provides authority and backend."""

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from threading import Lock
from time import time

from .execution import ExecutionBackend
from .models import ExecutionResult, TaskSpec, TaskStatus
from .organization import REGISTRY, ROLES, Employee
from .policy import Scope, _identifier, authorize_employee
from .sanitizer import sanitize
from .workflow_models import ExecutionPolicy


def _valid_id(value: object) -> bool:
    return _identifier(value) and sanitize(value) == value


@dataclass(frozen=True, slots=True)
class EmployeeRequest:
    employee_id: str
    project: str
    task: str
    session: str
    run: str
    attempt: int
    workspace: str
    profile: str
    action: str
    target: str
    prompt: str = field(repr=False)
    effort: str | None = None
    resume: bool = False

    def __post_init__(self):
        if not all(map(_valid_id, (
            self.employee_id, self.project, self.task, self.session, self.run,
            self.workspace, self.profile, self.action, self.target,
        ))):
            raise ValueError("Invalid execution identifier")
        if type(self.attempt) is not int or self.attempt < 1 or type(self.resume) is not bool:
            raise ValueError("Invalid attempt or resume flag")
        if type(self.prompt) is not str or (self.effort is not None and type(self.effort) is not str):
            raise ValueError("Expected text")
        TaskSpec(self.prompt, self.task)

    @property
    def scope(self) -> Scope:
        return Scope(self.employee_id, self.project, self.task, self.action, self.target)


@dataclass(frozen=True, slots=True)
class Grant:
    """An affirmative decision from the host's authenticated context, never wire input."""

    decision_id: str
    issuer: str
    request: EmployeeRequest
    issued_at: int
    expires_at: int
    author: str | None = None


@dataclass(frozen=True, slots=True)
class ExecutionMetadata:
    scope: Scope
    session: str
    run: str
    attempt: int
    workspace: str
    profile: str
    effort: str
    resumed: bool
    decision_id: str
    issuer: str
    status: TaskStatus
    usage: dict[str, int]


@dataclass(frozen=True, kw_only=True)
class EmployeePolicy(ExecutionPolicy):
    """Carry the authorized context to employee-aware backends without prompt injection."""

    scope: Scope
    workspace: str
    profile: str
    session: str
    run: str
    attempt: int
    effort: str
    decision_id: str
    issuer: str


class EmployeeExecutor:
    """One serialized session and replay ledger per trusted workspace backend."""

    def __init__(self, workspace: str, backend: ExecutionBackend,
                 authority: Callable[[], Grant | None], *, clock: Callable[[], float] = time):
        if not _valid_id(workspace):
            raise ValueError("Invalid workspace")
        self._workspace = workspace
        self._backend = backend
        self._authority = authority
        self._clock = clock
        self._lock = Lock()
        self._spent: set[str] = set()
        self._attempts: set[tuple[str, str, str, int]] = set()
        self._sessions: dict[str, tuple[Scope, str, str] | None] = {}
        self._threads: dict[str, str] = {}

    def _authorize(self, request: EmployeeRequest) -> tuple[Grant, str]:
        employee = REGISTRY.get(request.employee_id)
        if (not isinstance(employee, Employee) or employee.profile != request.profile
                or request.workspace != self._workspace):
            raise PermissionError("Unassigned employee, profile or workspace")
        grant = self._authority()
        if (type(grant) is not Grant or type(grant.request) is not EmployeeRequest
                or not _valid_id(grant.decision_id) or not _valid_id(grant.issuer)
                or grant.decision_id in self._spent or grant.request != request
                or type(grant.issued_at) is not int or type(grant.expires_at) is not int
                or not grant.issued_at <= self._clock() < grant.expires_at):
            raise PermissionError("Missing, mismatched or stale execution grant")
        effort = ROLES[employee.role].default_effort if request.effort is None else request.effort
        # Never translate an execution grant into a write or owner approval.
        if not authorize_employee(request.scope, effort=effort, author=grant.author):
            raise PermissionError("Employee policy denied execution")
        return grant, effort

    def execute(self, request: EmployeeRequest) -> tuple[ExecutionResult, ExecutionMetadata]:
        if type(request) is not EmployeeRequest:
            raise ValueError("Expected employee request")
        request = replace(request)  # Revalidate a private snapshot before any lookup.
        with self._lock:
            grant, effort = self._authorize(request)
            attempt = (request.project, request.task, request.run, request.attempt)
            if attempt in self._attempts:
                raise PermissionError("Attempt already dispatched")
            session = request.session
            thread = None
            if request.resume:
                binding = self._sessions.get(session)
                if not binding or binding[:2] != (request.scope, request.profile):
                    raise PermissionError("Unverified session ownership")
                thread = binding[2]
            elif session in self._sessions:
                raise PermissionError("Session already reserved")

            policy = EmployeePolicy(
                ephemeral=False, resume_thread_id=thread, scope=request.scope,
                workspace=request.workspace, profile=request.profile, session=session,
                run=request.run, attempt=request.attempt, effort=effort,
                decision_id=grant.decision_id, issuer=grant.issuer,
            )
            self._spent.add(grant.decision_id)
            self._attempts.add(attempt)
            # Exceptions or uncertain results leave the session closed.
            self._sessions[session] = None
            result = self._backend.run_policy(request.prompt, policy, task_id=request.task)
            returned = result.thread_id
            if _valid_id(returned):
                owner = self._threads.setdefault(returned, session)
                if owner != session:
                    self._sessions[owner] = None
                    raise PermissionError("Backend thread collision")
                if thread is not None and returned != thread:
                    raise PermissionError("Backend changed thread")
                if result.status == TaskStatus.SUCCEEDED:
                    self._sessions[session] = (request.scope, request.profile, returned)

            metadata = ExecutionMetadata(
                request.scope, session, request.run, request.attempt, request.workspace,
                request.profile, effort, request.resume, grant.decision_id, grant.issuer,
                result.status, dict(result.usage),
            )
            return result, metadata
