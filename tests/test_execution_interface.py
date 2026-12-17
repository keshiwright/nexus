import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, create_autospec, patch

from nexus_lab.codex_adapter import CodexAdapter
from nexus_lab.execution import ExecutionBackend
from nexus_lab.git_isolation import IsolatedWorkspace
from nexus_lab.models import ExecutionResult, TaskSpec, TaskStatus
from nexus_lab.orchestrator import Orchestrator
from nexus_lab.pipeline import PipelineEngine
from nexus_lab.workflow_models import ExecutionPolicy, ProductRequirement, WorkflowStage


class ExecutionInterfaceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir="."))).resolve()
        self.backend = create_autospec(ExecutionBackend, instance=True)
        self.factory = Mock(return_value=self.backend)
        self.failure = ExecutionResult(TaskStatus.TIMED_OUT, error="Deadline exceeded")

    def test_default_construction_preserves_patch_locations_and_executable(self):
        with patch("nexus_lab.orchestrator.CodexAdapter") as adapter:
            runner = Orchestrator(self.root, "codex.exe")
            adapter.assert_called_once_with(self.root, "codex.exe")
            self.assertIs(runner.adapter, adapter.return_value)

        engine = PipelineEngine(self.root, "codex.exe")
        engine.submit(ProductRequirement("task", "Plan", "Plan a change"))
        with patch("nexus_lab.pipeline.CodexAdapter") as adapter:
            adapter.return_value.run_policy.return_value = self.failure
            engine.run_task("task")
            adapter.assert_called_once_with(self.root, "codex.exe")

    def test_non_callable_factory_rejected(self):
        for cls in (Orchestrator, PipelineEngine):
            with self.subTest(cls=cls), self.assertRaisesRegex(ValueError, "factory"):
                cls(self.root, backend_factory=False)

    def test_codex_policy_reports_attempt_without_launching_cli(self):
        backend: ExecutionBackend = CodexAdapter(self.root)
        callback = Mock()
        with patch.object(CodexAdapter, "_execute", return_value=self.failure):
            result = backend.run_policy("Plan", ExecutionPolicy(), on_result=callback)
        callback.assert_called_once_with(self.failure)
        self.assertIs(result, self.failure)

    def test_task_callback_persists_attempt_before_final_result(self):
        runner = Orchestrator(self.root, backend_factory=self.factory)
        self.factory.assert_called_once_with(self.root)
        task = TaskSpec("Plan", task_id="task")

        def run(spec, *, on_result):
            self.assertIs(spec, task)
            on_result(self.failure)
            pending = runner.store.load(task.task_id)
            self.assertEqual(pending.status, TaskStatus.RUNNING)
            self.assertEqual(pending.attempts, 1)
            return self.failure

        self.backend.run.side_effect = run
        record = runner.run(task)
        self.assertIs(record.result, self.failure)
        self.assertEqual(runner.store.load("task").status, TaskStatus.TIMED_OUT)

    def test_task_exception_records_interruption_and_propagates(self):
        runner = Orchestrator(self.root, backend_factory=self.factory)
        self.backend.run.side_effect = RuntimeError("offline")
        with self.assertRaisesRegex(RuntimeError, "offline"):
            runner.run(TaskSpec("Plan", task_id="task"))
        record = runner.store.load("task")
        self.assertEqual(record.status, TaskStatus.FAILED)
        self.assertEqual(record.result.error, "Execution interrupted")

    def test_pipeline_uses_selected_worktree_and_forwards_each_policy(self):
        engine = PipelineEngine(self.root, backend_factory=self.factory)
        engine.submit(ProductRequirement(
            "task", "Plan", "Plan a change", branch_name="feature", use_worktree=True,
        ))
        self.factory.assert_not_called()
        path = self.root / "linked"
        path.mkdir()
        isolated = IsolatedWorkspace(self.root, path, "feature", True)
        planning = ExecutionPolicy(timeout_seconds=10)
        implementation = ExecutionPolicy(ephemeral=False, resume_thread_id="session")
        self.backend.run_policy.side_effect = [
            ExecutionResult(TaskStatus.SUCCEEDED, message="First step"), self.failure,
        ]
        with patch("nexus_lab.pipeline.create_isolated_workspace", return_value=isolated):
            record = engine.run_task(
                "task", planning_policy=planning, impl_policy=implementation,
            )
        self.assertEqual(self.factory.call_args_list, [call(path), call(path)])
        first, second = self.backend.run_policy.call_args_list
        self.assertIn("Plan a change", first.args[0])
        self.assertIn("First step", second.args[0])
        for invocation, policy in ((first, planning), (second, implementation)):
            self.assertIs(invocation.args[1], policy)
            self.assertEqual(invocation.kwargs, {"task_id": "task"})
        self.assertEqual(record.stage, WorkflowStage.FAILURE)
        self.assertEqual(engine.store.load_workflow("task").status, TaskStatus.TIMED_OUT)

    def test_pipeline_exception_propagates_and_allows_resume(self):
        engine = PipelineEngine(self.root, backend_factory=self.factory)
        engine.submit(ProductRequirement("task", "Plan", "Plan a change"))
        self.backend.run_policy.side_effect = [RuntimeError("offline"), self.failure]
        with self.assertRaisesRegex(RuntimeError, "offline"):
            engine.run_task("task")
        self.assertEqual(engine.store.load_workflow("task").stage, WorkflowStage.PLANNING)
        self.assertEqual(engine.run_task("task").status, TaskStatus.TIMED_OUT)
