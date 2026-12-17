import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection

from nexus_lab.dashboard import Dashboard, Server


class DashboardTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = folder.name
        self.app = Dashboard(self.root)

    def test_scenarios_and_restart(self):
        for case, status in zip("ABCDEF", ["accepted", "accepted", "escalated",
                                         "paused", "uncertain", "accepted"]):
            with self.subTest(case=case):
                project = self.app.command(dict(demo=case))
                for _ in range(4):
                    view = self.app.view(project)
                    if view["state"]["status"] == "awaiting-owner":
                        break
                    self.app.command(dict(project=project, action="step"))
                self.assertEqual(view["state"]["status"], "awaiting-owner")
                self.assertNotIn("script", view["state"])
                approve = dict(project=project, action="approve", digest=view["state"]["digest"])
                with self.assertRaises(PermissionError):
                    self.app.command(dict(approve, digest="stale"))
                with self.assertRaises(ValueError):
                    self.app.command(dict(project=project, action="start"))
                self.app.command(approve)
                with self.assertRaises(PermissionError):
                    self.app.command(approve)
                self.app.command(dict(project=project, action="start"))
                for _ in range(15):
                    if project not in self.app.timers:
                        break
                    self.app.timers[project] = 0
                    self.app.tick()
                result = self.app.view(project)
                self.assertEqual(result["state"]["status"], status)
                self.assertFalse(result["running"])
                events = result["state"]["events"]
                self.assertEqual([e["seq"] for e in events], list(range(1, len(events)+1)))
                self.assertEqual(Dashboard(self.root).view(project), result)
                if case == "A":
                    self.assertEqual(sum(a["charge"] for a in result["ledger"]["attempts"]), 6)
                if case == "F":
                    self.assertIn("blocked", [e["event"] for e in events])

    def test_structured_input_and_pause(self):
        task = dict(id="one", requirements=["a"], criteria=["b"])
        data = dict(project="sample", objective="approve", budget=50,
                    tasks=[task, dict(task, id="two", dependencies=["one"])])
        for bad in [dict(project="../bad"), dict(budget=True), dict(script=["ok"]),
                    dict(tasks=[dict(task, dependencies=["one"])]), dict(live=True)]:
            with self.assertRaises(ValueError):
                self.app.command(dict(data, **bad))
        self.assertFalse(self.app.view()["projects"])
        self.app.command(data)
        with self.assertRaises(FileExistsError):
            self.app.command(data)
        self.app.command(dict(project="sample", action="start"))
        self.app.tick()
        self.app.command(dict(project="sample", action="pause"))
        self.app.tick()
        view = self.app.view()
        self.assertFalse(view["running"])
        self.assertEqual(view["state"]["status"], "planning")
        self.assertEqual(len(view["ledger"]["attempts"]), 1)
        self.assertEqual(view["ledger"]["budgets"][0]["amount"], 50)

    def test_loopback_http(self):
        with Server(self.root, 0) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.05,))
            thread.start()
            try:
                def request(method, path, headers=None, body=None):
                    conn = HTTPConnection(server.host, timeout=5)
                    try:
                        conn.request(method, path, body=body, headers=headers or {})
                        response = conn.getresponse()
                        return response.status, response.read()
                    finally:
                        conn.close()

                self.assertEqual(server.server_address[0], "127.0.0.1")
                for path in ["/", "/app.js", "/style.css"]:
                    self.assertEqual(request("GET", path)[0], 200)
                self.assertEqual(request("GET", "/../pm.sqlite")[0], 404)
                self.assertEqual(request("GET", "/state", {"Host": "evil"})[0], 403)
                key = json.loads(request("GET", "/state")[1])["key"]
                good = {"Origin": "http://" + server.host, "X-Nexus": key,
                        "Content-Type": "application/json"}
                for bad in [{"Origin": "null"}, {"X-Nexus": ""}, {"Host": "evil"},
                            {"Content-Type": "text/plain"}]:
                    self.assertEqual(request("POST", "/command", good | bad, '{"demo":"A"}')[0], 403)
                self.assertEqual(request("POST", "/command", good, "{")[0], 400)
                self.assertEqual(request("POST", "/command", good, '{"demo":"A"}')[0], 200)
                self.assertEqual(len(server.app.projects), 1)
            finally:
                server.shutdown()
                thread.join()
