import unittest
from dataclasses import replace
from unittest.mock import patch

from nexus_lab.organization import (
    BACKENDS, EMPLOYEES, PROFILES, REGISTRY, ROLES, WORKERS, build_registry,
)
from nexus_lab.policy import (
    LIMITS, Approval, Limits, Scope, authorize_employee, authorize_worker,
)


def request(actor="dev-001", action="read"):
    return Scope(actor, "project", "task-1", action, "target-1")


class OrganizationTests(unittest.TestCase):
    def test_roster(self):
        expected = {
            "pm-001": ("Project Manager", "low", "medium"),
            "tech-001": ("Technical Lead", "medium", "medium"),
            "dev-001": ("Developer", "low", "medium"),
            "qa-001": ("QA Reviewer", "low", "medium"),
            "sec-001": ("Security Reviewer", "medium", "medium"),
            "doc-001": ("Technical Writer", "low", "low"),
        }
        self.assertEqual(len(REGISTRY), 16)
        self.assertEqual(len({e.display_name for e in EMPLOYEES}), 6)
        for key, values in expected.items():
            employee = REGISTRY[key]
            role = ROLES[employee.role]
            self.assertEqual((role.name, role.default_effort, role.max_effort), values)
            self.assertTrue(role.instructions)
            self.assertEqual(employee.session_keys, ("employee_id", "project", "task"))
            profile = PROFILES[employee.profile]
            self.assertEqual(profile.name, "GPT-6.3 Astra")
            self.assertEqual(BACKENDS[profile.backend].name, "Codex")
            self.assertTrue(authorize_employee(request(key)))

    def test_bad_registry(self):
        for changes in (dict(employee_id=""), dict(employee_id="unknown"),
                        dict(role="qa"), dict(profile="other"), dict(session_keys=())):
            with self.assertRaises(ValueError):
                build_registry((replace(EMPLOYEES[0], **changes), *EMPLOYEES[1:]))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            build_registry((EMPLOYEES[1], *EMPLOYEES[1:]))
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            build_registry(workers=(WORKERS[1], *WORKERS[1:]))
        with self.assertRaises(ValueError):
            build_registry(workers=WORKERS[:-1])

    def test_workers_are_disjoint(self):
        for worker in WORKERS:
            scope = request(worker.worker_id, worker.action)
            grant = Approval(scope, True, True)
            self.assertTrue(authorize_worker(scope, approval=grant))
            self.assertFalse(authorize_employee(scope, approval=grant))
            self.assertFalse(authorize_employee(request(worker.worker_id)))
            self.assertFalse(authorize_worker(replace(scope, action="infer")))
            self.assertFalse(hasattr(worker, "profile"))
        self.assertFalse(authorize_worker(request("dev-001", "test")))

    def test_limits(self):
        self.assertEqual(LIMITS, Limits(2, 1))
        for pair in ((3, 1), (2, 2), (0, 1), (1, True), (1.0, 1)):
            with self.assertRaises(ValueError):
                Limits(*pair)

    def test_invalid_requests(self):
        for field in ("actor", "task", "project", "action", "target"):
            for bad in ("", " ", None, [], "../x"):
                scope = replace(request(), **{field: bad})
                self.assertFalse(authorize_employee(scope))
                self.assertFalse(authorize_worker(scope))
        self.assertFalse(authorize_employee(request("unknown")))
        self.assertFalse(authorize_employee(request(action="idle")))
        self.assertFalse(authorize_employee(request(action="unknown")))
        for paid in (True, 0, None):
            self.assertFalse(authorize_employee(request(), paid_api=paid))

    def test_effort(self):
        self.assertTrue(authorize_employee(request(), effort="medium"))
        self.assertFalse(authorize_employee(request("doc-001"), effort="medium"))
        for level in ("high", "xhigh", "", [], 1):
            self.assertFalse(authorize_employee(request(), effort=level))

    def test_write_scope(self):
        for actor, action in (("dev-001", "implement"), ("doc-001", "document"),
                              ("workspace", "prepare-workspace")):
            scope = request(actor, action)
            check = authorize_worker if actor == "workspace" else authorize_employee
            self.assertFalse(check(scope))
            self.assertTrue(check(scope, approval=Approval(scope, True)))
            for flag in (False, 1, "true", None):
                self.assertFalse(check(scope, approval=Approval(scope, flag)))
            for field in ("actor", "task", "project", "action", "target"):
                other = replace(scope, **{field: "other"})
                self.assertFalse(check(scope, approval=Approval(other, True, True)))

    def test_role_permissions(self):
        for actor, action in (("pm-001", "plan"), ("tech-001", "design"),
                              ("qa-001", "review"), ("sec-001", "security-review")):
            self.assertTrue(authorize_employee(request(actor, action)))
            scope = request(actor, "implement")
            self.assertFalse(authorize_employee(scope, approval=Approval(scope, True, True)))

    def test_independent_approval(self):
        scope = request("qa-001", "approve")
        self.assertTrue(authorize_employee(scope, author="dev-001"))
        for author in (None, "qa-001", "unknown", "tests"):
            self.assertFalse(authorize_employee(scope, author=author))
        for author in ("dev-001", "doc-001"):
            self.assertFalse(authorize_employee(request("dev-001", "approve"), author=author))

    def test_owner_only(self):
        for actor, action in (("git", "push"), ("deployment", "deploy"),
                              ("budget", "override-budget"), ("sec-001", "sensitive")):
            scope = request(actor, action)
            check = authorize_employee if actor == "sec-001" else authorize_worker
            self.assertFalse(check(scope))
            for owner in (False, None, 1, "true"):
                self.assertFalse(check(scope, approval=Approval(scope, True, owner)))
            self.assertFalse(check(scope, approval=Approval(scope, False, True)))
            self.assertTrue(check(scope, approval=Approval(scope, True, True)))

    @patch("subprocess.Popen")
    @patch("os.system")
    def test_no_launch(self, system, popen):
        build_registry()
        self.assertTrue(authorize_employee(request()))
        self.assertFalse(authorize_employee(request(action="implement")))
        self.assertTrue(authorize_worker(request("scanner", "scan")))
        system.assert_not_called()
        popen.assert_not_called()
