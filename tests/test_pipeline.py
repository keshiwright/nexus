import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from nexus_lab.git_isolation import IsolatedWorkspace
from nexus_lab.models import ExecutionResult, Sandbox, TaskStatus
from nexus_lab.pipeline import PipelineEngine
from nexus_lab.queue_store import QueueStore
from nexus_lab.workflow_models import (
    AcceptanceCriterion, ExecutionPolicy, ProductRequirement, ReviewFinding, Severity,
    TestRunSummary, WorkflowCheckpoint, WorkflowStage,
)
from nexus_lab.workspace_lock import WorkspaceLock, WorkspaceLockedError


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir="."))).resolve()
        self.adapter = self.enterContext(patch("nexus_lab.pipeline.CodexAdapter", autospec=True))
        self.codex = self.adapter.return_value.run_policy
        self.codex.return_value = ExecutionResult(
            TaskStatus.SUCCEEDED, message="Use a queue", thread_id="thread-1",
        )
        self.run = self.enterContext(patch("nexus_lab.pipeline.subprocess.run"))
        self.run.return_value = subprocess.CompletedProcess([], 0, "stdout", "tests passed")
        self.engine = PipelineEngine(self.root, executable="codex.exe")
        self.requirement = ProductRequirement(
            "task", "Queue", "Store workflows", [AcceptanceCriterion("Preserve FIFO order")],
        )
        self.record = self.engine.submit(self.requirement)

    def test_auto_approval_persists_handoffs_and_runs_default_suite(self):
        self.assertEqual(self.engine.store.list_queue(), ["task"])
        self.assertEqual(self.record.stage, WorkflowStage.PLANNING)
        self.assertEqual(self.record.status, TaskStatus.PENDING)
        with self.assertRaises(FileExistsError):
            self.engine.submit(self.requirement)
        result = self.engine.run_task("task", auto_approve=True)
        self.assertEqual(result.stage, WorkflowStage.COMPLETION)
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertTrue(result.approved)
        self.assertEqual(result.completed_stages, [
            WorkflowStage.PLANNING, WorkflowStage.IMPLEMENTATION, WorkflowStage.TESTING,
            WorkflowStage.REVIEW, WorkflowStage.APPROVAL,
        ])
        self.assertEqual(self.engine.store.load_workflow("task"), result)
        self.assertEqual(QueueStore(self.root).load_workflow("task").test_result, result.test_result)
        self.assertEqual(self.codex.call_count, 2)
        planning, implementation = self.codex.call_args_list
        self.assertIn("Preserve FIFO order", planning.args[0])
        self.assertIn("Use a queue", implementation.args[0])
        self.assertEqual(planning.args[1], ExecutionPolicy(ephemeral=False))
        self.assertEqual(implementation.args[1], ExecutionPolicy(
            Sandbox.WORKSPACE_WRITE, approve_for_me=True, ephemeral=False,
        ))
        self.adapter.assert_called_with(self.root, "codex.exe")
        self.assertEqual(result.thread_id, "thread-1")
        for checkpoint in result.checkpoints[:2]:
            artifact_id, = checkpoint.artifact_ids
            path = self.root / ".nexus_state" / "artifacts" / "task" / f"{artifact_id}.json"
            artifact = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(artifact["stage"], checkpoint.stage)
            self.assertEqual(artifact["payload"]["thread_id"], "thread-1")
        self.run.assert_called_once_with(
            [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"],
            cwd=self.root, shell=False, stdin=subprocess.DEVNULL, capture_output=True,
            text=True, timeout=120,
        )
        self.assertIn("tests passed", result.test_results[-1].output)
        for operation in (self.engine.run_task, self.engine.cancel):
            with self.assertRaises(ValueError):
                operation("task")

    def test_rejection_requires_a_fix_retest_and_fresh_review(self):
        issue = ReviewFinding(Severity.HIGH, "Handle empty queues", "queue.py", 5)
        reviewer = Mock(side_effect=[([issue], False), ([], True)])
        result = self.engine.run_task("task", reviewer=reviewer)
        self.assertEqual(result.stage, WorkflowStage.COMPLETION)
        self.assertEqual(result.corrective_iterations, 1)
        self.assertEqual(result.findings, [issue])
        self.assertEqual(result.completed_stages[3:], [
            WorkflowStage.REVIEW, WorkflowStage.CORRECTION, WorkflowStage.TESTING,
            WorkflowStage.REVIEW, WorkflowStage.APPROVAL,
        ])
        self.assertEqual(self.codex.call_count, 3)
        prompt, policy = self.codex.call_args.args
        self.assertIn(issue.message, prompt)
        self.assertTrue(policy.approve_for_me)
        self.assertEqual(self.run.call_count, 2)
        self.assertEqual(reviewer.call_count, 2)
        self.assertEqual(len(self.engine.store.load_workflow("task").test_results), 2)

    def test_explicit_rejection_exhausts_limit_even_with_auto_approval(self):
        reviewer = Mock(return_value=([], False))
        result = self.engine.run_task("task", reviewer=reviewer, auto_approve=True)
        self.assertEqual(result.corrective_iterations, 2)
        self.assertEqual(self.codex.call_count, 4)
        self.assertEqual(self.run.call_count, 3)
        self.assertEqual(reviewer.call_count, 3)
        self.assertEqual(result.stage, WorkflowStage.FAILURE)
        self.assertEqual(result.status, TaskStatus.FAILED)
        self.assertIn("limit reached", result.error)
        self.assertFalse(result.cancelled)

    def test_external_review_resumes_correction_and_uses_latest_tests(self):
        self.run.side_effect = [
            subprocess.CompletedProcess([], 1, "", "broken test"),
            subprocess.CompletedProcess([], 0, "fixed", ""),
        ]
        pending = self.engine.run_task("task", test_command=["check", "a b"])
        self.assertEqual(self.run.call_args.args[0], ["check", "a b"])
        self.assertEqual(pending.stage, WorkflowStage.REVIEW)
        self.assertEqual(pending.status, TaskStatus.PENDING)
        fix = self.engine.submit_review("task", [], approved=True)
        self.assertEqual(fix.stage, WorkflowStage.CORRECTION)
        self.assertEqual(fix.corrective_iterations, 1)
        reopened = PipelineEngine(self.root)
        self.assertEqual(reopened.run_task("task").stage, WorkflowStage.REVIEW)
        self.assertIn("broken test", self.codex.call_args.args[0])
        result = reopened.submit_review("task", [], approved=True)
        self.assertEqual([r.passed for r in result.test_results], [False, True])
        self.assertEqual(result.stage, WorkflowStage.COMPLETION)
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertEqual(self.codex.call_count, 3)

    def test_approval_can_be_deferred_without_repeating_review(self):
        reviewer = Mock(return_value=([], None))
        waiting = self.engine.run_task("task", reviewer=reviewer)
        self.assertEqual(waiting.stage, WorkflowStage.APPROVAL)
        self.assertEqual(waiting.status, TaskStatus.PENDING)
        self.assertIsNone(waiting.approved)
        done = self.engine.run_task("task", reviewer=reviewer, auto_approve=True)
        self.assertEqual(done.stage, WorkflowStage.COMPLETION)
        reviewer.assert_called_once()
        self.run.assert_called_once()

    def test_stale_stage_resumes_at_first_unfinished_checkpoint(self):
        self.record.checkpoints.extend([
            WorkflowCheckpoint(WorkflowStage.PLANNING, "planned"),
            WorkflowCheckpoint(WorkflowStage.IMPLEMENTATION, "implemented"),
        ])
        self.record.status = TaskStatus.RUNNING
        self.engine.store.save_workflow(self.record)
        runner = Mock(return_value=TestRunSummary(True))
        result = PipelineEngine(self.root, test_runner=runner).run_task("task", auto_approve=True)
        self.assertEqual(result.stage, WorkflowStage.COMPLETION)
        runner.assert_called_once_with(self.root)
        self.adapter.assert_not_called()
        self.run.assert_not_called()

    def test_interrupted_retest_resumes_without_repeating_correction(self):
        runner = Mock(side_effect=[TestRunSummary(False), KeyboardInterrupt, TestRunSummary(True)])
        engine = PipelineEngine(self.root, test_runner=runner)
        with self.assertRaises(KeyboardInterrupt):
            engine.run_task("task", auto_approve=True)
        self.assertEqual(engine.store.load_workflow("task").stage, WorkflowStage.TESTING)
        result = engine.run_task("task", auto_approve=True)
        self.assertEqual(result.stage, WorkflowStage.COMPLETION)
        self.assertEqual(self.codex.call_count, 3)
        self.assertEqual(runner.call_count, 3)

    def test_history_round_trips_redacted_multiline_output(self):
        runner = Mock(side_effect=[
            TestRunSummary(False, "check", 1, 'password="hidden"\nfirst failure'),
            TestRunSummary(True, "check", 0, "passed"),
        ])
        engine = PipelineEngine(self.root, test_runner=runner)
        engine.run_task("task", auto_approve=True)
        restored = PipelineEngine(self.root).store.load_workflow("task")
        self.assertEqual(restored.test_results, [
            TestRunSummary(False, "check", 1, 'password="[REDACTED]"\nfirst failure'),
            TestRunSummary(True, "check", 0, "passed"),
        ])
        self.assertNotIn("hidden", self.codex.call_args.args[0])

    def test_invalid_inputs_do_not_dispatch_or_bypass_review(self):
        for kwargs in ({"auto_approve": 1}, {"test_command": "tests"}, {"impl_policy": False}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.engine.run_task("task", **kwargs)
        self.adapter.assert_not_called()
        self.record.stage = WorkflowStage.REVIEW
        self.engine.store.save_workflow(self.record)
        with self.assertRaisesRegex(ValueError, "test result"):
            self.engine.submit_review("task", [], approved=True)
        self.assertEqual(self.engine.store.load_workflow("task"), self.record)

    def test_cancel_persists_and_refuses_invalid_transitions(self):
        with self.assertRaises(ValueError):
            self.engine.submit_review("task", [], approved=True)
        result = self.engine.cancel("task", "stop password=hidden")
        self.assertEqual(result.stage, WorkflowStage.FAILURE)
        self.assertEqual(result.status, TaskStatus.FAILED)
        saved = PipelineEngine(self.root).store.load_workflow("task")
        self.assertTrue(saved.cancelled)
        self.assertEqual(saved.error, "stop password=[REDACTED]")
        with self.assertRaises(ValueError):
            self.engine.cancel("task")
        with self.assertRaises(ValueError):
            self.engine.run_task("task")
        with self.assertRaises(ValueError):
            self.engine.submit_review("task", [], approved=True)
        self.adapter.assert_not_called()

    def test_workspace_contention_does_not_mutate_record(self):
        with WorkspaceLock(self.root, "other"):
            with self.assertRaises(WorkspaceLockedError):
                self.engine.run_task("task")
        self.assertEqual(self.engine.store.load_workflow("task"), self.record)
        self.adapter.assert_not_called()

    def test_codex_failures_preserve_status_and_stop_execution(self):
        for status in (TaskStatus.FAILED, TaskStatus.TIMED_OUT):
            with self.subTest(status=status):
                self.engine.submit(ProductRequirement(status.value, "Task", "Run it"))
                self.codex.return_value = ExecutionResult(status, error="failure password=hidden")
                result = self.engine.run_task(status.value)
                self.assertEqual(result.stage, WorkflowStage.FAILURE)
                saved = self.engine.store.load_workflow(status.value)
                self.assertEqual(saved.status, status)
                self.assertEqual(saved.error, "failure password=[REDACTED]")
                self.assertFalse(saved.cancelled)
        self.run.assert_not_called()

    def test_test_timeout_is_reviewed_and_respects_zero_iteration_limit(self):
        self.engine.submit(ProductRequirement("once", "Task", "Run", max_corrective_iterations=0))
        self.run.side_effect = subprocess.TimeoutExpired("check", 120)
        failed = self.engine.run_task("once", auto_approve=True)
        self.assertEqual(failed.stage, WorkflowStage.FAILURE)
        self.assertIn("timed out", failed.test_result.output)
        self.assertEqual(failed.corrective_iterations, 0)
        self.assertEqual(self.codex.call_count, 2)

    @patch("nexus_lab.pipeline.create_isolated_workspace")
    def test_worktree_reused_after_external_review(self, isolate):
        path = self.root / "linked"
        path.mkdir()
        isolate.return_value = IsolatedWorkspace(self.root, path, "feature", True)
        self.engine.submit(ProductRequirement(
            "linked", "Task", "Run", branch_name="feature", use_worktree=True,
        ))
        planning = ExecutionPolicy(timeout_seconds=40)
        implementation = ExecutionPolicy(Sandbox.WORKSPACE_WRITE, timeout_seconds=60)
        pending = self.engine.run_task("linked", planning_policy=planning, impl_policy=implementation)
        self.assertEqual(pending.branch_name, "feature")
        self.assertEqual(pending.worktree_path, str(path))
        self.assertEqual([c.args[1] for c in self.codex.call_args_list], [planning, implementation])
        self.engine.submit_review("linked", [ReviewFinding(Severity.HIGH, "fix")], approved=True)
        result = PipelineEngine(self.root).run_task("linked", auto_approve=True)
        self.assertEqual(result.stage, WorkflowStage.COMPLETION)
        isolate.assert_called_once_with(self.root, "feature", use_worktree=True)
        self.assertEqual(self.adapter.call_args_list, [
            call(path, "codex.exe"), call(path, "codex.exe"), call(path, None),
        ])
        self.assertEqual([c.kwargs["cwd"] for c in self.run.call_args_list], [path, path])
