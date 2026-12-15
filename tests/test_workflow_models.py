import json
import unittest

from nexus_lab.models import Sandbox, TaskStatus
from nexus_lab.qa_gate import evaluate_qa_gate
from nexus_lab.workflow_models import (
    ALLOWED_TRANSITIONS, AcceptanceCriterion, ExecutionPolicy, ProductRequirement,
    ReviewFinding, Severity, TestRunSummary, WorkflowCheckpoint, WorkflowRecord,
    WorkflowStage, validate_transition,
)


class WorkflowModelTests(unittest.TestCase):
    def test_stages_and_transitions(self):
        stage = WorkflowStage
        self.assertEqual([item.value for item in stage], [
            "planning", "implementation", "testing", "review", "correction",
            "approval", "completion", "failure",
        ])
        self.assertEqual(set(ALLOWED_TRANSITIONS), set(stage))
        path = [
            stage.PLANNING, stage.IMPLEMENTATION, stage.TESTING, stage.REVIEW,
            stage.CORRECTION, stage.TESTING, stage.REVIEW, stage.APPROVAL,
            stage.CORRECTION, stage.TESTING, stage.REVIEW, stage.APPROVAL, stage.COMPLETION,
        ]
        valid = set(zip(path, path[1:]))
        for current in stage:
            if current not in (stage.COMPLETION, stage.FAILURE):
                valid.add((current, stage.FAILURE))
            for target in stage:
                with self.subTest(current=current, target=target):
                    if (current, target) in valid:
                        validate_transition(current, target)
                    else:
                        with self.assertRaises(ValueError):
                            validate_transition(current, target)
        with self.assertRaises(ValueError):
            validate_transition("unknown", stage.PLANNING)

    def test_policy_defaults_and_supported_combinations(self):
        self.assertEqual(ExecutionPolicy(), ExecutionPolicy(
            Sandbox.READ_ONLY, False, 300.0, 0, 1.0, True, None
        ))
        policy = ExecutionPolicy(
            sandbox="workspace-write", approve_for_me=True,
            ephemeral=False, resume_thread_id="thread",
        )
        self.assertIs(policy.sandbox, Sandbox.WORKSPACE_WRITE)
        self.assertFalse(policy.ephemeral)

    def test_policy_rejects_unsafe_or_invalid_settings(self):
        for kwargs in (
            {"approve_for_me": True}, {"resume_thread_id": "thread"},
            {"ephemeral": False, "resume_thread_id": " "}, {"ephemeral": 0},
            {"sandbox": "unknown"}, {"approve_for_me": "false"},
            {"timeout_seconds": 0}, {"timeout_seconds": float("inf")},
            {"backoff_seconds": float("nan")}, {"backoff_seconds": -1},
            {"max_retries": True}, {"max_retries": 6},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                ExecutionPolicy(**kwargs)

    def test_requirement_validation(self):
        for limit in (0, 1, 2):
            ProductRequirement("id", "title", "description", max_corrective_iterations=limit)
        for limit in (True, -1, 3, 1.0):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                ProductRequirement("id", "title", "description", max_corrective_iterations=limit)
        with self.assertRaises(ValueError):
            ProductRequirement("../id", "title", "description")
        with self.assertRaises(ValueError):
            ProductRequirement("id", "title", "description", ["invalid"])

    def test_nested_json_round_trip(self):
        record = WorkflowRecord(
            requirement=ProductRequirement(
                "task-1", "Queue", "Persist tasks", [AcceptanceCriterion("FIFO", met=True)],
                branch_name="feature/queue", use_worktree=True,
            ),
            policy=ExecutionPolicy(Sandbox.WORKSPACE_WRITE, approve_for_me=True),
            stage=WorkflowStage.REVIEW, status=TaskStatus.RUNNING, corrective_iterations=1,
            checkpoints=[WorkflowCheckpoint(WorkflowStage.TESTING, "tested", ["report"])],
            findings=[ReviewFinding(Severity.MEDIUM, "Check coverage", "tests.py", 3)],
            test_result=TestRunSummary(True, "unittest", 0, "OK"), approved=False,
        )
        data = json.loads(json.dumps(record.to_dict()))
        restored = WorkflowRecord.from_dict(data)
        self.assertEqual(restored, record)
        self.assertIs(restored.policy.sandbox, Sandbox.WORKSPACE_WRITE)
        self.assertIs(restored.stage, WorkflowStage.REVIEW)
        self.assertIs(restored.status, TaskStatus.RUNNING)
        self.assertIs(restored.checkpoints[0].stage, WorkflowStage.TESTING)
        self.assertIs(restored.findings[0].severity, Severity.MEDIUM)
        self.assertIsInstance(data["requirement"], dict)

    def test_invalid_nested_state_cannot_bypass_validation(self):
        data = WorkflowRecord(ProductRequirement("id", "title", "description")).to_dict()
        for update in (
            {"policy": {"approve_for_me": True}}, {"stage": "unknown"},
            {"corrective_iterations": 3}, {"test_result": {"passed": "false"}},
            {"findings": [{"severity": "other", "message": "invalid"}]},
            {"checkpoints": {}}, {"approved": 0},
        ):
            with self.subTest(update=update), self.assertRaises(ValueError):
                WorkflowRecord.from_dict(data | update)


class QAGateTests(unittest.TestCase):
    def test_nonblocking_findings_pass_even_at_limit(self):
        findings = [ReviewFinding(level, "note") for level in ("medium", "low", "info")]
        for approved in (None, True):
            result = evaluate_qa_gate(
                TestRunSummary(True), findings, corrective_iterations=2, approved=approved
            )
            self.assertTrue(result.passed)
            self.assertEqual(result.blocking_findings, [])
            self.assertEqual(result.corrective_iteration, 2)
            self.assertIs(result.next_stage, WorkflowStage.APPROVAL)

    def test_each_blocker_can_request_correction(self):
        for passed, approved, findings in (
            (False, True, []), (True, False, []),
            (True, True, [ReviewFinding(Severity.CRITICAL, "critical")]),
            (True, None, [ReviewFinding(Severity.HIGH, "high")]),
        ):
            with self.subTest(passed=passed, approved=approved, findings=findings):
                result = evaluate_qa_gate(
                    TestRunSummary(passed), findings, corrective_iterations=0, approved=approved
                )
                self.assertFalse(result.passed)
                self.assertTrue(result.reason)
                self.assertIs(result.next_stage, WorkflowStage.CORRECTION)
                self.assertEqual(result.blocking_findings, findings)
                self.assertEqual(result.corrective_iteration, 1)

    def test_blockers_preserve_order_and_stop_at_limit(self):
        findings = [ReviewFinding(level, "issue") for level in ("high", "info", "critical")]
        for count, limit, stage, expected in (
            (1, 2, WorkflowStage.CORRECTION, 2), (2, 2, WorkflowStage.FAILURE, 2),
            (0, 0, WorkflowStage.FAILURE, 0), (2, 1, WorkflowStage.FAILURE, 2),
        ):
            with self.subTest(count=count, limit=limit):
                result = evaluate_qa_gate(
                    TestRunSummary(False), findings, corrective_iterations=count,
                    max_corrective_iterations=limit, approved=False,
                )
                self.assertFalse(result.passed)
                self.assertEqual(result.blocking_findings, [findings[0], findings[2]])
                self.assertIs(result.next_stage, stage)
                self.assertEqual(result.corrective_iteration, expected)

    def test_invalid_gate_inputs(self):
        for count, limit, approved in ((-1, 2, None), (True, 2, None), (0, 3, True), (0, 2, 0)):
            with self.assertRaises(ValueError):
                evaluate_qa_gate(
                    TestRunSummary(True), [], corrective_iterations=count,
                    max_corrective_iterations=limit, approved=approved,
                )
