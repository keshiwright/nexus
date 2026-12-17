"""Static Phase 1 identities. No execution backend is loaded here."""

from dataclasses import dataclass
from types import MappingProxyType


@dataclass(frozen=True)
class Backend:
    name: str
    paid_api: bool = False


@dataclass(frozen=True)
class ModelProfile:
    name: str
    backend: str


BACKENDS = MappingProxyType({"codex": Backend("Codex")})
PROFILES = MappingProxyType({"astra": ModelProfile("GPT-6.3 Astra", "codex")})
EFFORTS = ("low", "medium")
SESSION_KEYS = ("employee_id", "project", "task")


@dataclass(frozen=True)
class Role:
    name: str
    instructions: str
    default_effort: str
    capabilities: frozenset[str]
    max_effort: str = "medium"


ROLES = MappingProxyType({
    "pm": Role("Project Manager", "Plan work and define acceptance criteria.",
               "low", frozenset({"read", "plan"})),
    "tech": Role("Technical Lead", "Design changes and review technical decisions.",
                 "medium", frozenset({"read", "design", "review"})),
    "dev": Role("Developer", "Implement scoped changes and report verification.",
                "low", frozenset({"read", "implement"})),
    "qa": Role("QA Reviewer", "Verify acceptance criteria independently.",
               "low", frozenset({"read", "review", "approve"})),
    "sec": Role("Security Reviewer", "Inspect security risks and report findings.",
                "medium", frozenset({"read", "security-review", "sensitive"})),
    "doc": Role("Technical Writer", "Maintain approved documentation.",
                "low", frozenset({"read", "document"}), "low"),
})


@dataclass(frozen=True)
class Employee:
    employee_id: str
    display_name: str
    role: str
    profile: str = "astra"
    session_keys: tuple[str, ...] = SESSION_KEYS


EMPLOYEES = (
    Employee("pm-001", "Mira", "pm"),
    Employee("tech-001", "Theo", "tech"),
    Employee("dev-001", "Dana", "dev"),
    Employee("qa-001", "Quinn", "qa"),
    Employee("sec-001", "Sam", "sec"),
    Employee("doc-001", "Robin", "doc"),
)


@dataclass(frozen=True)
class Worker:
    worker_id: str
    name: str
    action: str


WORKERS = (
    Worker("scheduler", "Task Scheduler", "schedule"),
    Worker("workspace", "Workspace Manager", "prepare-workspace"),
    Worker("tests", "Test Runner", "test"),
    Worker("scanner", "Security Scanner", "scan"),
    Worker("git", "Git Manager", "push"),
    Worker("deployment", "Deployment Executor", "deploy"),
    Worker("resources", "Resource Monitor", "monitor-resources"),
    Worker("budget", "Resource Manager", "override-budget"),
    Worker("usage", "Usage Monitor", "monitor-usage"),
    Worker("context", "Context Manager", "inspect-context"),
)


def build_registry(employees=EMPLOYEES, workers=WORKERS):
    """Validate the fixed roster before indexing. No implicit role reassignment."""
    registry = {}
    names = set()
    for records, expected, kind in (
        (employees, EMPLOYEES, Employee), (workers, WORKERS, Worker)
    ):
        records = tuple(records)
        if len(records) != len(expected):
            raise ValueError("Incomplete or extra identities")
        for record in records:
            if type(record) is not kind or record not in expected:
                raise ValueError("Invalid identity or configuration")
            if kind is Employee:
                key = record.employee_id
                name = record.display_name
                role = ROLES.get(record.role)
                profile = PROFILES.get(record.profile)
                backend = BACKENDS.get(profile.backend) if profile else None
                if (
                    key != f"{record.role}-001" or record.session_keys != SESSION_KEYS
                    or not role or not role.instructions.strip()
                    or role.default_effort not in EFFORTS or role.max_effort not in EFFORTS
                    or EFFORTS.index(role.default_effort) > EFFORTS.index(role.max_effort)
                    or not backend or backend.paid_api is not False
                ):
                    raise ValueError("Invalid employee configuration")
            else:
                key = record.worker_id
                name = record.name
                if not key.isascii() or not key.isalpha() or not record.action.strip():
                    raise ValueError("Invalid worker configuration")
            if key in registry:
                raise ValueError("Duplicate identity")
            if not name.strip() or name in names:
                raise ValueError("Invalid or duplicate display name")
            names.add(name)
            registry[key] = record
    return MappingProxyType(registry)


REGISTRY = build_registry()
