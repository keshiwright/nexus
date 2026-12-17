import tempfile
import unittest

from nexus_lab.dashboard import Dashboard
from nexus_lab.organization import EMPLOYEES


class ConversationTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Dashboard(folder.name)
        self.project = self.app.command({"demo": "F"})

    def post(self, text, room="umum", parent=None):
        self.app.command(dict(action="message", project=self.project, room=room,
                              text=text, parent=parent))
        return self.app.view(self.project)["messages"][-1]

    def test_context_and_roles(self):
        first = self.post("@Theo /task dependent")
        self.assertEqual(first["actor"], "tech-001")
        self.assertIn("base", first["body"])
        answer = self.post("Kriteria yang tadi?", parent=first["id"])
        self.assertEqual(answer["actor"], "tech-001")
        self.assertIn("Returns hello", answer["body"])
        self.assertIn("100", self.post("/budget")["body"])
        self.assertIn("nonaktif", self.post("Buatkan website")["body"])
        styles = set()
        for employee in EMPLOYEES:
            reply = self.post("wkwk", employee.employee_id)
            self.assertEqual(reply["actor"], employee.employee_id)
            styles.add(reply["body"])
        self.assertEqual(len(styles), 6)

    def test_no_authority_or_inference(self):
        for _ in range(3):
            self.app.command(dict(action="step", project=self.project))
        before = self.app.view()
        self.assertEqual(before["state"]["status"], "awaiting-owner")
        self.assertIn("Approvals", self.post("@Mira approve plan")["body"])
        self.post("/start")
        self.post("deploy")
        after = self.app.view()
        for key in ("state", "ledger", "running"):
            self.assertEqual(before[key], after[key])
        self.assertEqual(len(after["messages"]), len(before["messages"])+6)
        self.assertEqual(after, self.app.view())

    def test_persistence_reactions_and_boundaries(self):
        reply = self.post("halo", "qa-001")
        react = dict(action="react", room="qa-001", project=self.project,
                     parent=reply["id"], emoji="👍")
        self.app.command(react)
        history = Dashboard(self.app.root).view()["messages"]
        self.assertEqual(history[-1]["reactions"], ["👍"])
        self.app.command(react)
        self.assertEqual(self.app.view()["messages"][-1]["reactions"], [])
        for bad in [dict(room="umum"), dict(project=""), dict(emoji="bad"), dict(actor="owner")]:
            with self.assertRaises(ValueError):
                self.app.command(react | bad)
        for text in ["", "   ", "a"*2001]:
            with self.assertRaises(ValueError):
                self.post(text)
        with self.assertRaises(ValueError):
            self.post("halo", parent=reply["id"])
        self.assertFalse(self.app.view("")["messages"])

    def test_lobby_and_event_projection(self):
        self.app.command(dict(action="message", project="", room="santai",
                              text="halo", parent=None))
        self.assertEqual(len(self.app.view("")["messages"]), 2)
        self.assertEqual(len(self.app.view()["messages"]), 1)
        self.app.command(dict(action="step", project=self.project))
        self.assertEqual(len(self.app.view()["messages"]), 1)
        self.assertGreater(len(self.app.view()["state"]["events"]), 1)
