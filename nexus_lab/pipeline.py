"""Run and resume local workflows, leaving review and approval to the caller."""

import json
import subprocess
import sys
from collections.abc import Callable
from dataclasses import asdict, replace
from pathlib import Path

from .codex_adapter import CodexAdapter
from .execution import BackendFactory, ExecutionBackend
from .git_isolation import create_isolated_workspace
from .models import Sandbox, TaskStatus
from .qa_gate import evaluate_qa_gate
from .queue_store import QueueStore
from .sanitizer import sanitize, sanitize_data
from .state_store import _local_path
from .workflow_models import (
    ExecutionPolicy, HandoffArtifact, ProductRequirement, ReviewFinding, TestRunSummary,
    WorkflowCheckpoint, WorkflowRecord, WorkflowStage, validate_transition,
)
from .workspace_lock import WorkspaceLock


_CODEX_NEXT = {
    WorkflowStage.PLANNING: WorkflowStage.IMPLEMENTATION,
    WorkflowStage.IMPLEMENTATION: WorkflowStage.TESTING,
    WorkflowStage.CORRECTION: WorkflowStage.TESTING,
}
_TERMINAL = (WorkflowStage.COMPLETION, WorkflowStage.FAILURE)
_WORKSPACE = "Workspace prepared\n"
_CANCELLED = "Cancelled\n"
_TEST = "Test result\n"


def _test_checkpoint(result: TestRunSummary) -> WorkflowCheckpoint:
    # The queue redacts strings again on read/write. Keep free text out of
    # embedded JSON so redaction cannot break escaping or swallow newlines.
    header = json.dumps([result.passed, result.exit_code])
    summary = f"{_TEST}{header}\n{result.command}\0{result.output}"
    return WorkflowCheckpoint(WorkflowStage.TESTING, summary)


def _test_summary(checkpoint: WorkflowCheckpoint) -> TestRunSummary:
    header, body = checkpoint.summary.removeprefix(_TEST).split("\n", 1)
    passed, code = json.loads(header)
    command, output = body.split("\0", 1)
    return TestRunSummary(passed, command, code, output)


class _PipelineRecord(WorkflowRecord):
    """Project pipeline state from checkpoints without changing the queue schema.

    The shared model stores the latest test result and derives task_id from the
    requirement. Checkpoints retain earlier results and session information.
    """

    @property
    def completed_stages(self) -> list[WorkflowStage]:
        return [c.stage for c in self.checkpoints if not c.summary.startswith(_WORKSPACE)]

    @property
    def worktree_path(self) -> str | None:
        for checkpoint in self.checkpoints:
            if checkpoint.summary.startswith(_WORKSPACE):
                return checkpoint.summary.removeprefix(_WORKSPACE)
        return None

    @property
    def branch_name(self) -> str | None:
        return self.requirement.branch_name if self.worktree_path else None

    @property
    def thread_id(self) -> str | None:
        for checkpoint in reversed(self.checkpoints):
            if checkpoint.stage in _CODEX_NEXT and checkpoint.summary.startswith("Thread "):
                return checkpoint.summary.partition("\n")[0].removeprefix("Thread ") or None
        return None

    @property
    def test_results(self) -> list[TestRunSummary]:
        results = [
            _test_summary(c)
            for c in self.checkpoints
            if c.stage == WorkflowStage.TESTING and c.summary.startswith(_TEST)
        ]
        if self.test_result is not None and (not results or results[-1] != self.test_result):
            results.append(self.test_result)
        return results

    @property
    def cancelled(self) -> bool:
        return bool(
            self.checkpoints and self.checkpoints[-1].stage == WorkflowStage.FAILURE
            and self.checkpoints[-1].summary.startswith(_CANCELLED)
        )

    @property
    def error(self) -> str | None:
        if self.checkpoints and self.checkpoints[-1].stage == WorkflowStage.FAILURE:
            reason = self.checkpoints[-1].summary.partition("\n")[2]
            return reason if self.cancelled else reason or None
        return None


class _PipelineStore(QueueStore):
    def load_workflow(self, task_id: str) -> _PipelineRecord:
        return _PipelineRecord(**vars(super().load_workflow(task_id)))


def _transition(record: WorkflowRecord, target: WorkflowStage) -> None:
    validate_transition(record.stage, target)
    record.stage = target


def _resume(record: _PipelineRecord) -> None:
    """Advance stale stage pointers without reusing tests from before a fix."""
    completed = record.completed_stages
    while record.stage in completed:
        stage = record.stage
        if stage == WorkflowStage.TESTING:
            if completed.count(stage) <= record.corrective_iterations:
                break
            _transition(record, WorkflowStage.REVIEW)
        elif stage == WorkflowStage.CORRECTION:
            if completed.count(stage) < record.corrective_iterations:
                break
            _transition(record, WorkflowStage.TESTING)
        elif stage in _CODEX_NEXT:
            _transition(record, _CODEX_NEXT[stage])
        elif stage == WorkflowStage.REVIEW and completed.count(stage) > record.corrective_iterations:
            # Each rejected review already consumed one iteration.
            _transition(record, WorkflowStage.APPROVAL)
        else:
            break


def _prompt(record: WorkflowRecord) -> str:
    requirement = record.requirement
    instruction = {
        WorkflowStage.PLANNING: "Plan the implementation and verification. Do not edit files.",
        WorkflowStage.IMPLEMENTATION: "Implement the requirement and its tests.",
        WorkflowStage.CORRECTION: "Correct the implementation based on the latest review.",
    }[record.stage]
    lines = [instruction, requirement.title, requirement.description]
    lines.extend(f"- {item.description}" for item in requirement.acceptance_criteria)
    if record.stage != WorkflowStage.PLANNING:
        source = (WorkflowStage.PLANNING if record.stage == WorkflowStage.IMPLEMENTATION
                  else WorkflowStage.REVIEW)
        for checkpoint in reversed(record.checkpoints):
            if checkpoint.stage == source and not checkpoint.summary.startswith(_WORKSPACE):
                lines.append(checkpoint.summary)
                break
    if record.stage == WorkflowStage.CORRECTION and record.test_result:
        if not record.test_result.passed:
            lines.append(record.test_result.output[-6000:])
    return sanitize("\n".join(lines))


class PipelineEngine:
    def __init__(
        self, workspace: Path, executable: str | Path | None = None,
        test_runner: Callable[[Path], TestRunSummary] | None = None,
        *, backend_factory: BackendFactory | None = None,
    ):
        self.store = _PipelineStore(workspace)
        self.workspace = self.store.workspace
        self.executable = executable
        if test_runner is not None and not callable(test_runner):
            raise ValueError("Expected a callable test runner")
        self.test_runner = test_runner
        if backend_factory is not None and not callable(backend_factory):
            raise ValueError("Expected a callable backend factory")
        self.backend_factory = backend_factory

    def submit(self, requirement: ProductRequirement) -> WorkflowRecord:
        record = _PipelineRecord(requirement=requirement, stage=WorkflowStage.PLANNING)
        self.store.enqueue(record)
        return record

    def _load_active(self, task_id: str) -> _PipelineRecord:
        record = self.store.load_workflow(task_id)
        if record.stage in _TERMINAL or record.cancelled:
            raise ValueError("Workflow is terminal or cancelled")
        return record

    def _fail(
        self, record: WorkflowRecord, reason: str | None, status: TaskStatus = TaskStatus.FAILED,
        *, cancelled: bool = False,
    ) -> None:
        _transition(record, WorkflowStage.FAILURE)
        record.status = status
        prefix = _CANCELLED if cancelled else "Failed\n"
        record.checkpoints.append(WorkflowCheckpoint(record.stage, prefix + sanitize(reason or "")))
        self.store.save_workflow(record)

    def cancel(self, task_id: str, reason: str = "Cancelled by user") -> WorkflowRecord:
        if not isinstance(reason, str):
            raise ValueError("Expected a cancellation reason")
        with WorkspaceLock(self.workspace, task_id):
            record = self._load_active(task_id)
            self._fail(record, reason, cancelled=True)
            return record

    def submit_review(
        self, task_id: str, findings: list[ReviewFinding], *, approved: bool,
    ) -> WorkflowRecord:
        if type(approved) is not bool:
            raise ValueError("Approval must be boolean")
        with WorkspaceLock(self.workspace, task_id):
            record = self._load_active(task_id)
            if record.stage != WorkflowStage.REVIEW:
                raise ValueError("Workflow is not awaiting review")
            self._review(record, findings, approved, auto_approve=False)
            return record

    def _review(
        self, record: _PipelineRecord, findings: list[ReviewFinding],
        approved: bool | None, *, auto_approve: bool,
    ) -> None:
        results = record.test_results
        if not results:
            raise ValueError("Review requires a test result")
        # Keep the audit history, but only this review can block the current fix.
        decision = evaluate_qa_gate(
            results[-1], findings, corrective_iterations=record.corrective_iterations,
            max_corrective_iterations=record.requirement.max_corrective_iterations,
            approved=approved,
        )
        findings = [ReviewFinding(**sanitize_data(asdict(item))) for item in findings]
        record.findings.extend(findings)
        record.corrective_iterations = decision.corrective_iteration
        record.approved = (True if auto_approve else approved) if decision.passed else False
        summary = "\n".join([decision.reason, *(str(item) for item in findings)])
        record.checkpoints.append(WorkflowCheckpoint(record.stage, summary))
        if decision.next_stage == WorkflowStage.FAILURE:
            self._fail(record, decision.reason)
            return
        _transition(record, decision.next_stage)
        record.status = TaskStatus.PENDING
        self.store.save_workflow(record)
        if record.stage == WorkflowStage.APPROVAL and record.approved:
            self._complete(record)

    def _complete(self, record: WorkflowRecord) -> None:
        record.approved = True
        record.checkpoints.append(WorkflowCheckpoint(record.stage, "Approved"))
        _transition(record, WorkflowStage.COMPLETION)
        record.status = TaskStatus.SUCCEEDED
        self.store.save_workflow(record)

    def _execution_workspace(self, record: _PipelineRecord) -> Path:
        requirement = record.requirement
        if requirement.branch_name is None:
            return self.workspace
        saved_path = record.worktree_path
        if saved_path is None:
            isolated = create_isolated_workspace(
                self.workspace, requirement.branch_name, use_worktree=requirement.use_worktree,
            )
            path = isolated.workspace_path
        else:
            path = Path(saved_path)
        if not path.is_relative_to(self.workspace) or not _local_path(path).is_dir():
            raise ValueError("Invalid execution workspace")
        if saved_path is None:
            record.checkpoints.append(WorkflowCheckpoint(record.stage, _WORKSPACE + str(path)))
            self.store.save_workflow(record)
        return path

    def _run_tests(self, workspace: Path, command: list[str] | None) -> TestRunSummary:
        if self.test_runner is not None:
            result = self.test_runner(workspace)
            if (not isinstance(result, TestRunSummary) or not isinstance(result.command, str)
                    or "\0" in result.command or not isinstance(result.output, str)):
                raise ValueError("Expected a test run summary")
            return TestRunSummary(**sanitize_data(asdict(result)))
        command = command or [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
        label = sanitize(subprocess.list2cmdline(command))
        try:
            run = subprocess.run(
                command, cwd=workspace, shell=False, stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=120,
            )
        except subprocess.TimeoutExpired:
            return TestRunSummary(False, label, output="Tests timed out after 120 seconds")
        except OSError as exc:
            return TestRunSummary(False, label, output=sanitize(str(exc)))
        output = sanitize("\n".join(filter(None, (run.stdout, run.stderr))))
        return TestRunSummary(run.returncode == 0, label, run.returncode, output)

    def _run_codex(
        self, record: WorkflowRecord, workspace: Path, policy: ExecutionPolicy,
    ) -> None:
        record.policy = policy
        adapter: ExecutionBackend = (
            CodexAdapter(workspace, self.executable)
            if self.backend_factory is None else self.backend_factory(workspace)
        )
        result = adapter.run_policy(_prompt(record), policy, task_id=record.task_id)
        if result.status != TaskStatus.SUCCEEDED:
            self._fail(record, result.error, result.status)
            return
        artifact = HandoffArtifact(
            record.task_id, stage=record.stage, summary=sanitize(result.message),
            payload={"thread_id": result.thread_id},
        )
        self.store.save_artifact(artifact)
        summary = f"Thread {result.thread_id or ''}\n{artifact.summary}"
        record.checkpoints.append(WorkflowCheckpoint(
            record.stage, sanitize(summary), [artifact.artifact_id],
        ))
        _transition(record, _CODEX_NEXT[record.stage])
        self.store.save_workflow(record)

    def run_task(
        self, task_id: str, *, planning_policy: ExecutionPolicy | None = None,
        impl_policy: ExecutionPolicy | None = None, test_command: list[str] | None = None,
        reviewer: Callable[[WorkflowRecord], tuple[list[ReviewFinding], bool | None]] | None = None,
        auto_approve: bool = False,
    ) -> WorkflowRecord:
        if type(auto_approve) is not bool:
            raise ValueError("Automatic approval must be boolean")
        if reviewer is not None and not callable(reviewer):
            raise ValueError("Expected a callable reviewer")
        for policy in (planning_policy, impl_policy):
            if policy is not None and not isinstance(policy, ExecutionPolicy):
                raise ValueError("Expected an execution policy")
        if test_command is not None and (not isinstance(test_command, list) or not all(
            isinstance(arg, str) and "\0" not in arg for arg in test_command
        )):
            raise ValueError("Expected a test command argument list")
        planning = planning_policy or ExecutionPolicy(sandbox=Sandbox.READ_ONLY, ephemeral=False)
        implementation = impl_policy or ExecutionPolicy(
            sandbox=Sandbox.WORKSPACE_WRITE, approve_for_me=True, ephemeral=False,
        )
        with WorkspaceLock(self.workspace, task_id):
            record = self._load_active(task_id)
            workspace = self._execution_workspace(record)
            _resume(record)
            while record.stage not in _TERMINAL:
                if record.stage == WorkflowStage.APPROVAL:
                    if record.approved or auto_approve:
                        self._complete(record)
                    break
                if record.stage == WorkflowStage.REVIEW:
                    if reviewer is None and not auto_approve:
                        record.status = TaskStatus.PENDING
                        self.store.save_workflow(record)
                        break
                    findings, approved = reviewer(record) if reviewer is not None else ([], None)
                    self._review(record, findings, approved, auto_approve=auto_approve)
                    continue

                record.status = TaskStatus.RUNNING
                self.store.save_workflow(record)
                if record.stage == WorkflowStage.TESTING:
                    result = self._run_tests(workspace, test_command)
                    record.test_result = result
                    record.checkpoints.append(_test_checkpoint(result))
                    _transition(record, WorkflowStage.REVIEW)
                    self.store.save_workflow(record)
                else:
                    policy = planning if record.stage == WorkflowStage.PLANNING else implementation
                    if record.stage == WorkflowStage.CORRECTION:
                        policy = replace(policy, approve_for_me=True)
                    self._run_codex(record, workspace, policy)
            return record
