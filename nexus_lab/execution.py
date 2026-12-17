"""Structural execution contract shared by tasks and workflows."""

from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from .models import ExecutionResult, TaskSpec
from .workflow_models import ExecutionPolicy


class ExecutionBackend(Protocol):
    """Execute in one workspace, reporting each attempt to the optional callback."""

    def run(
        self, spec: TaskSpec, *, on_result: Callable[[ExecutionResult], None] | None = None,
    ) -> ExecutionResult: ...

    def run_policy(
        self, prompt: str, policy: ExecutionPolicy, *, task_id: str = "policy-run",
        on_result: Callable[[ExecutionResult], None] | None = None,
    ) -> ExecutionResult: ...


# The caller selects the workspace. The factory owns backend-specific configuration.
BackendFactory = Callable[[Path], ExecutionBackend]
