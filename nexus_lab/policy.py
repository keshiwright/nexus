"""Pure validation of proposed actions. No dispatch, reservations or side effects."""

import re
from dataclasses import dataclass

from .organization import EFFORTS, REGISTRY, ROLES, Employee, Worker


@dataclass(frozen=True)
class Limits:
    max_ai_executions: int = 2
    max_writers_per_project: int = 1

    def __post_init__(self):
        for value, ceiling in ((self.max_ai_executions, 2), (self.max_writers_per_project, 1)):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError("Invalid execution limit")


LIMITS = Limits()
_OWNER_ONLY = frozenset({"push", "deploy", "sensitive", "override-budget"})
_WRITES = _OWNER_ONLY | {"implement", "document", "prepare-workspace"}


@dataclass(frozen=True)
class Scope:
    actor: str
    project: str
    task: str
    action: str
    target: str


@dataclass(frozen=True)
class Approval:
    scope: Scope
    approved: bool
    product_owner: bool = False


def _identifier(value: object) -> bool:
    return type(value) is str and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value))


def _valid_scope(scope: Scope) -> bool:
    return type(scope) is Scope and all(_identifier(v) for v in (
        scope.actor, scope.project, scope.task, scope.action, scope.target
    ))


def _scope_allowed(scope: Scope, approval: Approval | None) -> bool:
    if scope.action not in _WRITES:
        return True
    return (
        type(approval) is Approval
        and _valid_scope(approval.scope)
        and approval.scope == scope
        and approval.approved is True
        and type(approval.product_owner) is bool
        and (scope.action not in _OWNER_ONLY or approval.product_owner)
    )


def authorize_employee(
    scope: Scope, *, effort: str | None = None, approval: Approval | None = None,
    author: str | None = None, paid_api: bool = False,
) -> bool:
    """Validate a task-bound AI request using only the assigned model profile."""
    if not _valid_scope(scope) or paid_api is not False:
        return False
    employee = REGISTRY.get(scope.actor)
    if not isinstance(employee, Employee):
        return False
    role = ROLES[employee.role]
    if scope.action not in role.capabilities:
        return False
    if scope.action == "approve" and (
        not _identifier(author) or author == scope.actor
        or not isinstance(REGISTRY.get(author), Employee)
    ):
        return False
    level = role.default_effort if effort is None else effort
    return (
        type(level) is str and level in EFFORTS
        and EFFORTS.index(level) <= EFFORTS.index(role.max_effort)
        and _scope_allowed(scope, approval)
    )


def authorize_worker(scope: Scope, *, approval: Approval | None = None) -> bool:
    """Validate a deterministic operation. Workers have no inference interface."""
    if not _valid_scope(scope):
        return False
    worker = REGISTRY.get(scope.actor)
    return (
        isinstance(worker, Worker)
        and scope.action == worker.action
        and _scope_allowed(scope, approval)
    )
