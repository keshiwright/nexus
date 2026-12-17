import json
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from unittest.mock import Mock, patch

from nexus_lab.employee_execution import EmployeeExecutor, EmployeeRequest, Grant
from nexus_lab.hub_adapter import HubAdapter, HubError
from nexus_lab.models import Sandbox, TaskSpec, TaskStatus
from nexus_lab.workflow_models import ExecutionPolicy


SID = "ses_" + "a" * 16
RID = "run_" + "b" * 12
TID = "turn_" + "c" * 12
SECRET = "x" * 43  # Synthetic fixture only.


def response(status, body):
    reply = Mock(status=status, length=0)
    reply.getheader.return_value = "application/json; charset=utf-8"
    reply.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
    return reply


def turn(status="completed", **changes):
    return dict({"id": TID, "run_id": RID, "status": status, "permission_mode": "read-only",
                 "prompt": "inspect", "usage": None, "output": "ok",
                 "cli_session_id": None if status == "running" else "cli-1", "error": None}, **changes)


def session(*turns, **changes):
    last = turns[-1]["status"] if turns else None
    running = last == "running"
    body = dict(id=SID, agent_id="astra", model="gpt-6.3-astra", variant=None,
                project=str(Path.cwd().resolve()), turns=turns, turn_count=len(turns),
                lifecycle_status="running" if running else "idle", last_turn_status=last,
                active_run_id=turns[-1]["run_id"] if running else None,
                cli_session_linked=any(t.get("cli_session_id") for t in turns))
    body.update(changes)
    return response(200 if turns else 201, {"session": body})


def accepted(rid=RID, tid=TID):
    return response(202, {"run_id": rid, "turn_id": tid})


def contradictory(reply):
    body = json.loads(reply.read.return_value)
    body["error"] = {"code": "persistence_failed", "message": "Failed to save"}
    return response(reply.status, body)


class HubTests(unittest.TestCase):
    def setUp(self):
        self.factory = self.enterContext(patch("nexus_lab.hub_adapter.HTTPConnection"))
        self.conn = self.factory.return_value
        self.new_executor()

    def new_executor(self):
        self.adapter = HubAdapter(Path.cwd(), workspace="local", project="lab",
                                  port=9123, token=SECRET)
        self.authority = Mock()
        self.executor = EmployeeExecutor("local", self.adapter, self.authority, clock=lambda: 10)
        self.request = EmployeeRequest("dev-001", "lab", "task", "logical", "run", 1,
                                       "local", "astra", "read", "revision", "inspect")

    def simulate(self, *responses):
        # Test only. Hub v0.2 cannot satisfy this gate.
        self.enterContext(patch("nexus_lab.hub_adapter._require_effort"))
        self.conn.getresponse.side_effect = responses

    def execute(self, **changes):
        request = replace(self.request, **changes)
        self.authority.return_value = Grant(f"d{request.attempt}", "host", request, 0, 20)
        return self.executor.execute(request)

    def test_real_effort_gate_and_generic_entry_points(self):
        for i, effort in enumerate((None, "low", "medium", "high"), 1):
            with self.assertRaises(PermissionError):
                self.execute(effort=effort, session=f"s{i}", attempt=i)
        with self.assertRaises(PermissionError):
            self.adapter.run(TaskSpec("inspect"))
        with self.assertRaises(PermissionError):
            self.adapter.run_policy("inspect", ExecutionPolicy(ephemeral=False))
        self.factory.assert_not_called()

    def test_rejections_before_transport(self):
        self.simulate()
        for i, fields in enumerate((dict(prompt=SECRET), dict(action="implement"),
                                    dict(project="other"), dict(prompt="a" * 100001),
                                    dict(run=SECRET), dict(resume=True)), 1):
            with self.assertRaises(PermissionError):
                self.execute(attempt=i, session=f"s{i}", **fields)
        for path in ("/api/settings", "//example.org", "/api/sessions/../turns"):
            with self.assertRaises(PermissionError):
                self.adapter._http("POST", path, {}, 202, 0)
        for port in (True, 65536, "example.org"):
            with self.assertRaises(ValueError):
                HubAdapter(Path.cwd(), workspace="local", project="lab", port=port, token=SECRET)
        self.factory.assert_not_called()

    def test_success_and_continuation(self):
        rid, tid = "run_" + "d" * 12, "turn_" + "e" * 12
        first = turn(output=SECRET, usage={"source": "codex turn.completed",
                                          "input_tokens": 0, "total_tokens": 7,
                                          "raw": {"output_tokens": 7, "cached_input_tokens": 0}})
        second = turn(id=tid, run_id=rid)
        self.simulate(session(), accepted(), session(first), session(first), accepted(rid, tid),
                      session(first, second), session(first, second))
        result, meta = self.execute()
        self.assertEqual((result.status, result.thread_id), (TaskStatus.SUCCEEDED, SID))
        self.assertEqual(meta.usage, {"output_tokens": 7, "cached_input_tokens": 0})
        self.assertNotIn(SECRET, repr((result, asdict(meta), self.adapter.runs, self.adapter)))
        result, meta = self.execute(attempt=2, resume=True)
        self.assertEqual(result.usage, {})
        self.assertEqual(self.adapter.inspect(RID).message, "[REDACTED]")
        record = self.adapter.lookup(rid)
        self.assertEqual((record.policy.scope, record.policy.session, record.policy.run,
                          record.policy.attempt), (meta.scope, "logical", "run", 2))
        self.assertEqual((record.session_id, record.turn_id), (SID, tid))
        calls = self.conn.request.call_args_list
        self.assertEqual(sum(c.args[1] == "/api/sessions" for c in calls), 1)
        for call, creation in zip(calls, self.factory.call_args_list):
            method, path, payload, headers = call.args
            self.assertEqual(creation.args, ("127.0.0.1", 9123))
            self.assertTrue(headers["X-Nexus-Token"] == SECRET)
            self.assertEqual(headers["Host"], "127.0.0.1:9123")
            if method == "POST":
                self.assertEqual(headers["Origin"], "http://127.0.0.1:9123")
                self.assertNotIn(SECRET.encode(), payload)
            if path.endswith("/turns"):
                self.assertEqual(json.loads(payload), {"prompt": "inspect",
                                 "permission_mode": "read-only", "approved": False})

    def test_session_scope_and_server_drift(self):
        self.simulate(session(), accepted(), session(turn()), session(turn(cli_session_id="foreign")))
        self.execute()
        for fields in (dict(employee_id="qa-001"), dict(project="other"), dict(task="other")):
            with self.assertRaises(PermissionError):
                self.execute(attempt=2, resume=True, **fields)
        self.assertEqual(self.conn.request.call_count, 3)
        result, _ = self.execute(attempt=2, resume=True)
        self.assertEqual(result.error, "session/invalid_response")
        self.assertEqual(self.conn.request.call_count, 4)

    def test_invalid_policy_flags(self):
        self.simulate(session(), accepted(), session(turn()))
        self.execute()
        policy = self.adapter.lookup(RID).policy
        for fields in (dict(sandbox=Sandbox.WORKSPACE_WRITE), dict(max_retries=1),
                       dict(ephemeral=True)):
            with self.assertRaises(PermissionError):
                self.adapter.run_policy("inspect", replace(policy, **fields), task_id="task")
        self.assertEqual(self.conn.request.call_count, 3)

    def test_auth_redirect_and_bad_sessions(self):
        denied = {"error": {"code": "unauthorized", "message": "Missing or invalid access token."}}
        self.simulate(response(401, denied), response(302, {}), response(201, b"{"),
                      session(project="other"), session(agent_id="other"), session(id="../bad"),
                      session(cli_session_linked=True), response(201, b'{"a":1,"a":2}'))
        for i in range(1, 9):
            result, _ = self.execute(attempt=i, session=f"s{i}")
            self.assertEqual(result.status, TaskStatus.FAILED)
            if i <= 2:
                self.assertIn(("access_denied", "redirect_rejected")[i-1], result.error)
        self.assertEqual([c.args[1] for c in self.conn.request.call_args_list], ["/api/sessions"] * 8)

    def test_failed_turns(self):
        for i, code in enumerate(("quota_exhausted", "timeout", "cli_failed", SECRET), 1):
            with self.subTest(code=code):
                sid, rid, tid = f"ses_{i:016x}", f"run_{i:012x}", f"turn_{i:012x}"
                failed = turn("failed", id=tid, run_id=rid, error={"code": code})
                self.simulate(session(id=sid), accepted(rid, tid), session(failed, id=sid))
                result, _ = self.execute(attempt=i, session=f"s{i}")
                expected = TaskStatus.TIMED_OUT if code == "timeout" else TaskStatus.FAILED
                self.assertEqual(result.status, expected)
                self.assertEqual(result.error, "hub_failed" if code == SECRET else code)

    @patch("nexus_lab.hub_adapter.sleep")
    def test_poll_until_completion_without_cli_link(self, pause):
        self.simulate(session(), accepted(), session(turn("running")),
                      session(turn(cli_session_id=None, usage=None), cli_session_linked=False))
        result, _ = self.execute()
        self.assertEqual(result.status, TaskStatus.SUCCEEDED)
        self.assertIsNone(result.thread_id)
        self.assertEqual(result.usage, {})
        pause.assert_called_once()
        with self.assertRaises(PermissionError):
            self.execute(attempt=2, resume=True)
        self.assertEqual(self.conn.request.call_count, 4)

    def test_ambiguous_start_never_replayed(self):
        for i, failure in enumerate((TimeoutError(SECRET), ConnectionResetError(SECRET),
                                     accepted("../bad"), response(202, b"bad")), 1):
            self.simulate(session(id=f"ses_{i:016x}"), failure)
            result, _ = self.execute(attempt=i, session=f"s{i}")
            self.assertIn("ambiguous_execution", result.error)
            self.assertNotIn(SECRET, repr(result))
            with self.assertRaises(PermissionError):
                self.execute(attempt=i, session=f"s{i}")
            with self.assertRaises(PermissionError):
                self.execute(attempt=10+i, session=f"s{i}", resume=True)
            self.assertEqual(self.conn.request.call_count, 2*i)
        self.assertFalse(self.adapter.runs)

    def test_timeout_then_inspect_and_cancel(self):
        self.simulate(session(), accepted(), TimeoutError(SECRET), session(turn("running")),
                      response(200, {"run_id": RID, "status": "cancelling"}),
                      session(turn("cancelled")))
        result, _ = self.execute()
        self.assertEqual(result.status, TaskStatus.TIMED_OUT)
        self.assertEqual(result.error, "outcome_unknown/client_timeout")
        with self.assertRaises(PermissionError):
            self.adapter.cancel("run_" + "f"*12)
        self.assertEqual(self.adapter.inspect(RID).status, TaskStatus.RUNNING)
        self.assertEqual(self.adapter.cancel(RID), "cancelling")
        self.assertEqual(self.conn.request.call_args.args[:3], ("POST", f"/api/runs/{RID}/stop", b"{}"))
        self.assertEqual(self.adapter.inspect(RID).error, "cancelled")
        with self.assertRaises(PermissionError):
            self.adapter.cancel(RID)

    def test_invalid_result_or_stop(self):
        invalid = {"source": "codex turn.completed", "raw": {"input_tokens": True}}
        self.simulate(session(), accepted(), session(turn(usage=invalid)),
                      session(turn(usage=invalid)), session(turn("running")),
                      response(200, {"run_id": "other", "status": "completed"}))
        result, _ = self.execute()
        self.assertEqual(result.error, "outcome_unknown/invalid_response")
        with self.assertRaises(HubError):
            self.adapter.inspect(RID)
        self.assertEqual(self.adapter.inspect(RID).status, TaskStatus.RUNNING)
        with self.assertRaises(HubError):
            self.adapter.cancel(RID)
        with self.assertRaises(PermissionError):
            self.adapter.cancel(RID)

    def test_cycle1_ownership(self):
        self.simulate(session(), accepted(), TimeoutError(),
                      response(200, {"run_id": RID, "status": "cancelling"}))
        self.execute()
        with self.assertRaises(PermissionError):
            self.adapter.cancel(RID)
        self.assertEqual(self.conn.request.call_count, 3)

    def test_cycle1_quarantine(self):
        self.simulate(session(), accepted(), TimeoutError(), session(turn("running")),
                      session(turn(run_id="run_" + "d"*12)),
                      response(200, {"run_id": RID, "status": "cancelling"}))
        self.execute()
        self.assertEqual(self.adapter.inspect(RID).status, TaskStatus.RUNNING)
        with self.assertRaises(HubError):
            self.adapter.inspect(RID)
        with self.assertRaises(PermissionError):
            self.adapter.cancel(RID)
        self.assertEqual(self.conn.request.call_count, 5)

    def test_cycle1_http_quota(self):
        error = {"error": {"code": "quota_exhausted", "message": "untrusted"}}
        self.simulate(session(), response(500, error))
        result, _ = self.execute()
        self.assertTrue(result.error.startswith("outcome_unknown/"), result.error)
        self.assertEqual(self.conn.request.call_count, 2)

    def verified_run(self, *replies):
        self.new_executor()
        self.simulate(session(), accepted(), TimeoutError(), session(turn("running")), *replies)
        self.execute()
        self.assertEqual(self.adapter.inspect(RID).status, TaskStatus.RUNNING)

    def assert_local_denial(self, operation, error):
        before = self.conn.request.call_count
        try:
            with self.assertRaises(error):
                operation(RID)
        finally:
            self.assertEqual(self.conn.request.call_count, before)

    def test_exceptional_stop_conflicts(self):
        wrong = {"run_id": "run_" + "d"*12, "status": "completed"}
        for fields in ({"error": {}}, {"extra": True}, {"status": "invalid"}):
            with self.subTest(fields=fields):
                self.verified_run(response(200, wrong | fields), session(turn("running")))
                with self.assertRaises(HubError):
                    self.adapter.cancel(RID)
                self.assert_local_denial(self.adapter.inspect, HubError)
                self.assert_local_denial(self.adapter.cancel, PermissionError)

    def test_exceptional_stop_recovery(self):
        valid = {"run_id": RID, "status": "cancelling"}
        for name, reply in (
            ("error", contradictory(response(200, valid))),
            ("missing", response(200, {"status": "completed"})),
            ("json", response(200, b"{")), ("timeout", TimeoutError()),
            ("http", response(500, {"error": {"code": "internal_error"}})),
        ):
            with self.subTest(name=name):
                self.verified_run(reply, session(turn("running")), response(200, valid))
                before = self.conn.request.call_count
                with self.assertRaises(HubError):
                    self.adapter.cancel(RID)
                self.assertEqual(self.conn.request.call_count, before + 1)
                self.assert_local_denial(self.adapter.cancel, PermissionError)
                self.assertEqual(self.adapter.inspect(RID).status, TaskStatus.RUNNING)
                self.assertEqual(self.adapter.cancel(RID), "cancelling")
                self.assertEqual(self.conn.request.call_count, before + 3)

    def test_exceptional_stop_single_use(self):
        for status in ("cancelling", "completed", "cancelled", "failed"):
            with self.subTest(status=status):
                reply = response(200, {"run_id": RID, "status": status})
                self.verified_run(reply, reply)
                self.assertEqual(self.adapter.cancel(RID), status)
                self.assert_local_denial(self.adapter.cancel, PermissionError)

    def test_exceptional_history_conflict(self):
        conflict = contradictory(session(turn(run_id="run_" + "d"*12)))
        self.simulate(session(), accepted(), session(turn()), conflict, session(turn()), accepted())
        self.assertEqual(self.execute()[0].status, TaskStatus.SUCCEEDED)
        with self.assertRaises(HubError):
            self.adapter.inspect(RID)
        self.assert_local_denial(self.adapter.inspect, HubError)
        self.assert_local_denial(self.adapter.cancel, PermissionError)
        before = self.conn.request.call_count
        result, _ = self.execute(resume=True, attempt=2)
        self.assertEqual(result.error, "session/invalid_response")
        self.assertEqual(self.conn.request.call_count, before)

    def test_cycle2_create_envelope(self):
        self.simulate(contradictory(session()), accepted(), session(turn()))
        result, _ = self.execute()
        self.assertEqual(result.error, "session/invalid_response")
        self.assertEqual(self.conn.request.call_count, 1)
        self.assertFalse(self.adapter.runs)

    def test_cycle2_read_envelope(self):
        self.simulate(session(), accepted(), contradictory(session(turn())))
        result, _ = self.execute()
        self.assertEqual(result.error, "outcome_unknown/invalid_response")
        with self.assertRaises(PermissionError):
            self.execute(attempt=2, resume=True)
        self.assertEqual(self.conn.request.call_count, 3)

    def test_cycle2_stop_envelope(self):
        stop = response(200, {"run_id": RID, "status": "completed"})
        self.simulate(session(), accepted(), TimeoutError(), session(turn("running")),
                      contradictory(stop), session(turn("cancelled")))
        self.execute()
        self.assertEqual(self.adapter.inspect(RID).status, TaskStatus.RUNNING)
        with self.assertRaisesRegex(HubError, "^invalid_response$"):
            self.adapter.cancel(RID)
        self.assertEqual(self.adapter.inspect(RID).error, "cancelled")
        self.assertEqual(self.conn.request.call_count, 6)

    def test_cycle1_ack_error(self):
        self.simulate(session(), response(202, {"run_id": RID, "turn_id": TID,
                                               "error": {"code": "cli_failed"}}), session(turn()))
        result, _ = self.execute()
        self.assertEqual(result.error, "ambiguous_execution/invalid_response")
        self.assertFalse(self.adapter.runs)
        self.assertEqual(self.conn.request.call_count, 2)

    def test_cycle1_prompt(self):
        self.simulate(session(), accepted(), session(turn(prompt=SECRET)))
        result, meta = self.execute(prompt="private request")
        self.assertEqual(result.error, "outcome_unknown/invalid_response")
        for sensitive in (SECRET, "private request"):
            self.assertNotIn(sensitive, repr((result, meta, self.adapter.runs)))
        with self.assertRaises(PermissionError):
            self.execute(attempt=2, resume=True)
        self.assertEqual(self.conn.request.call_count, 3)

    def test_cycle1_prompt_drift(self):
        self.simulate(session(), accepted(), session(turn()), session(turn(prompt="changed")),
                      response(500, {}))
        self.execute()
        result, _ = self.execute(attempt=2, resume=True)
        self.assertEqual(result.error, "session/invalid_response")
        self.assertEqual(self.conn.request.call_count, 4)

    def test_cycle1_usage(self):
        for i, usage in enumerate(({"input_tokens": 0}, {"raw": {"input_tokens": 0}},
                                   {"source": "other", "raw": {"output_tokens": 4}},
                                   {"source": "codex turn.completed", "input_tokens": 0}), 1):
            with self.subTest(case=i):
                sid = f"ses_{i:016x}"
                rid, tid = f"run_{i:012x}", f"turn_{i:012x}"
                item = turn(id=tid, run_id=rid, usage=usage, cli_session_id=f"cli-{i}")
                self.simulate(session(id=sid), accepted(rid, tid), session(item, id=sid))
                result, meta = self.execute(attempt=i, session=f"s{i}")
                self.assertEqual(result.status, TaskStatus.SUCCEEDED)
                self.assertEqual((result.usage, meta.usage), ({}, {}))
