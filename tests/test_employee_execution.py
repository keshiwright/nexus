import json
import unittest
from dataclasses import asdict, replace
from unittest.mock import Mock

from nexus_lab.employee_execution import EmployeeExecutor, EmployeeRequest, Grant
from nexus_lab.execution import ExecutionBackend
from nexus_lab.models import ExecutionResult, Sandbox, TaskStatus
from nexus_lab.organization import EMPLOYEES, ROLES, WORKERS
from nexus_lab.policy import Approval


class EmployeeExecutionTests(unittest.TestCase):
    def setUp(self):
        self.request = EmployeeRequest(
            "dev-001", "lab", "task", "session", "run", 1, "local", "astra",
            "read", "revision-1", "private prompt",
        )
        self.backend = Mock(spec=ExecutionBackend)
        self.backend.run_policy.return_value = ExecutionResult(
            TaskStatus.SUCCEEDED, thread_id="thread-1", usage={"input_tokens": 5},
        )
        self.authority = Mock()
        self.executor = EmployeeExecutor("local", self.backend, self.authority, clock=lambda: 100)
        self.grant = Grant("decision", "host", self.request, 90, 110)
        self.authority.return_value = self.grant

    def issue(self, request, **fields):
        fields.setdefault("decision_id", f"decision-{request.run}-{request.attempt}")
        self.authority.return_value = replace(self.grant, request=request, **fields)
        return request

    def denied(self, request):
        before = list(self.backend.mock_calls)
        with self.assertRaises(PermissionError):
            self.executor.execute(request)
        self.assertEqual(self.backend.mock_calls, before)

    def test_validation(self):
        for key in ("employee_id", "project", "task", "session", "run", "workspace",
                    "profile", "action", "target"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                replace(self.request, **{key: "../outside"})
        for fields in (dict(task="CON"), dict(prompt=" "), dict(attempt=True), dict(attempt=0),
                       dict(resume=1), dict(effort=1), dict(project="ghp_redacted")):
            with self.assertRaises(ValueError):
                replace(self.request, **fields)
        self.assertFalse(self.backend.mock_calls)

    def test_roster_defaults_and_metadata(self):
        for employee in EMPLOYEES:
            name = employee.employee_id
            request = replace(self.request, employee_id=name, session=name, run=name)
            self.backend.run_policy.return_value = ExecutionResult(
                TaskStatus.SUCCEEDED, thread_id="thread-" + name, usage={"input_tokens": 5},
            )
            result, metadata = self.executor.execute(self.issue(request))
            self.assertEqual(metadata.scope.actor, name)
            self.assertEqual(metadata.profile, "astra")
            self.assertEqual(metadata.effort, ROLES[employee.role].default_effort)
            self.assertEqual(metadata.usage, result.usage)
            self.assertNotIn(request.prompt, json.dumps(asdict(metadata)))
            call = self.backend.run_policy.call_args
            self.assertEqual(call.kwargs, {"task_id": request.task})
            prompt, policy = call.args
            self.assertEqual(prompt, request.prompt)
            self.assertEqual(policy.sandbox, Sandbox.READ_ONLY)
            self.assertFalse(policy.approve_for_me or policy.ephemeral or policy.max_retries)
            self.assertIsNone(policy.resume_thread_id)

    def test_resume_only_same_owner_and_permissions(self):
        self.executor.execute(self.request)
        resume = replace(self.request, attempt=2, resume=True)
        for fields in (dict(employee_id="qa-001"), dict(project="other"), dict(task="other"),
                       dict(target="revision-2"), dict(session="unknown"), dict(resume=False),
                       dict(workspace="other"), dict(profile="other")):
            self.denied(self.issue(replace(resume, **fields)))
        _, metadata = self.executor.execute(self.issue(replace(resume, effort="medium")))
        self.assertEqual(metadata.effort, "medium")
        self.assertTrue(metadata.resumed)
        self.assertEqual(self.backend.run_policy.call_args.args[1].resume_thread_id, "thread-1")

    def test_action_is_part_of_ownership(self):
        qa = replace(self.request, employee_id="qa-001")
        self.executor.execute(self.issue(qa))
        self.denied(self.issue(replace(qa, action="review", resume=True, attempt=2)))

    def test_worker_cannot_infer(self):
        for worker in WORKERS:
            self.denied(self.issue(replace(self.request, employee_id=worker.worker_id)))

    def test_policy_denials_even_with_grant(self):
        for fields in (dict(effort="high"), dict(effort=""), dict(profile="other"),
                       dict(employee_id="doc-001", effort="medium"), dict(action="approve"),
                       dict(action="implement"), dict(employee_id="sec-001", action="sensitive")):
            self.denied(self.issue(replace(self.request, **fields)))

    def test_no_caller_authority(self):
        approval = Approval(self.request.scope, True, True)
        for fields in (dict(approval=approval), dict(author="dev-001"), dict(grant=self.grant)):
            with self.assertRaises(TypeError):
                self.executor.execute(self.request, **fields)
        self.assertFalse(self.backend.mock_calls)
        for value in (None, approval, replace(self.grant, issuer=""),
                      replace(self.grant, issued_at=101), replace(self.grant, expires_at=100)):
            self.authority.return_value = value
            self.denied(self.request)

    def test_grant_covers_entire_request(self):
        for fields in (dict(employee_id="qa-001"), dict(project="other"), dict(task="other"),
                       dict(session="other"), dict(run="other"), dict(attempt=2),
                       dict(prompt="changed"), dict(target="other"), dict(effort="medium")):
            self.denied(replace(self.request, **fields))

    def test_qa_requires_trusted_independent_author(self):
        qa = replace(self.request, employee_id="qa-001", action="approve")
        for author in (None, "qa-001", "git", "unknown"):
            self.denied(self.issue(qa, author=author))
        self.executor.execute(self.issue(qa, author="dev-001"))
        self.assertEqual(self.backend.run_policy.call_count, 1)

    def test_exception_consumes_grant_and_attempt(self):
        self.backend.run_policy.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            self.executor.execute(self.request)
        new = replace(self.request, session="new")
        self.denied(self.issue(replace(new, attempt=2), decision_id="decision"))
        self.denied(self.issue(new))
        self.denied(self.issue(replace(self.request, resume=True, attempt=2)))

    def test_unknown_or_failed_thread_cannot_resume(self):
        for index, (status, thread) in enumerate((
            (TaskStatus.SUCCEEDED, None), (TaskStatus.SUCCEEDED, "-bad"),
            (TaskStatus.FAILED, "failed"),
        )):
            request = replace(self.request, session=str(index), run=str(index))
            self.backend.run_policy.return_value = ExecutionResult(status, thread_id=thread)
            self.executor.execute(self.issue(request))
            self.denied(self.issue(replace(request, resume=True, attempt=2)))

    def test_resume_cannot_switch_threads(self):
        self.executor.execute(self.request)
        self.backend.run_policy.return_value = ExecutionResult(
            TaskStatus.SUCCEEDED, thread_id="thread-2",
        )
        with self.assertRaises(PermissionError):
            self.executor.execute(self.issue(replace(self.request, resume=True, attempt=2)))
        self.denied(self.issue(replace(self.request, resume=True, attempt=3)))

    def test_thread_collision_quarantines_both_sessions(self):
        self.executor.execute(self.request)
        qa = replace(self.request, employee_id="qa-001", session="qa", run="qa")
        with self.assertRaises(PermissionError):
            self.executor.execute(self.issue(qa))
        self.assertIsNone(self.backend.run_policy.call_args.args[1].resume_thread_id)
        for request in (qa, self.request):
            self.denied(self.issue(replace(request, resume=True, attempt=2)))
