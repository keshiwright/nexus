import tempfile
import unittest
from threading import Thread
from unittest.mock import patch

from nexus_lab.dashboard import Dashboard
from nexus_lab.models import CodexEvent
from nexus_lab.resources import Paused, Request
from nexus_lab.policy import Scope


class Fake:
    blocker = None

    def __init__(self):
        self.calls = []

    def stream(self, prompt, **options):
        self.calls.append((prompt, options))
        yield CodexEvent("agent.delta", message="Hei ")
        yield CodexEvent("agent.delta", message="@Sam")
        yield CodexEvent("turn.completed", usage={"input_tokens": 12, "output_tokens": 0})


class InferenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.app = Dashboard(folder.name)
        self.pool = self.app.chat.pool
        self.manager = self.pool.manager
        self.fake = Fake()
        self.manager.budget("0.lobby", 50000)
        for room in ("umum", "qa-001", "pm-001"):
            self.manager.budget("0.lobby", 50000, task=room)

    def post(self, text, room="umum"):
        threads = []

        def worker(**kwargs):
            threads.append(Thread(**kwargs))
            return threads[-1]

        with patch("nexus_lab.conversation.Thread", worker):
            self.app.command(dict(project="", room=room, action="message", parent=None, text=text))
        for thread in threads:
            thread.join(timeout=15)
            self.assertFalse(thread.is_alive())
        return self.app.view("")["messages"]

    def test_locked_by_default(self):
        self.assertEqual(self.app.view("")["conversation"]["mode"], "mock")
        with self.assertRaises(PermissionError):
            self.pool.backend.stream("hi", profile="astra", effort="low")
        self.assertEqual(len(self.post("@Mira @Theo @Mira halo")), 3)
        self.assertFalse(self.manager.snapshot()["attempts"])

    def test_group_context_and_usage(self):
        self.pool.backend = self.fake
        self.post("privat", "qa-001")
        rows = self.post("@Theo @Mira @Theo @Dana @Sam halo")
        self.assertEqual([r["actor"] for r in rows[-3:]], ["tech-001", "pm-001", "dev-001"])
        self.assertEqual(len(self.fake.calls), 4)
        self.assertNotIn("privat", self.fake.calls[-1][0])
        self.assertIn("Hei @Sam", self.fake.calls[-1][0])
        self.assertEqual(self.fake.calls[1][1], dict(profile="astra", effort="low"))
        self.assertEqual(rows[-1]["usage"]["output_tokens"], 0)
        self.assertIsNone(rows[-1]["usage"]["cached_tokens"])
        self.app = Dashboard(self.app.root)
        self.app.chat.pool.backend = self.fake
        self.post("lanjut", "qa-001")
        self.assertIn("privat", self.fake.calls[-1][0])
        self.post("/status")
        self.assertEqual(len(self.fake.calls), 5)

    def test_stream_and_quota(self):
        self.pool.backend = self.fake
        updates = []
        self.pool.reply("", "umum", "pm-001", "hi", updates.append)
        self.assertEqual(updates, ["Hei ", "Hei @Sam"])
        self.manager.observe("exhausted")
        self.assertIn("Dijeda", self.post("halo")[-1]["body"])
        self.assertEqual(len(self.fake.calls), 1)

    def test_shared_capacity_budget_and_ambiguous_result(self):
        self.pool.backend = self.fake
        self.manager.budget("0.lobby", 1)
        self.post("halo")
        self.assertFalse(self.fake.calls)
        self.manager.budget("0.lobby", 50000)
        for p in ("one", "two"):
            self.manager.budget(p, 10)
            self.manager.budget(p, 10, task="umum")
            self.manager.admit(Request(Scope("pm-001", p, "umum", "read", p), p, p, 1, 1))
        self.post("halo")
        self.assertFalse(self.fake.calls)
        self.manager.settle("one", 1, "done", "succeeded")
        self.manager.settle("two", 1, "done2", "succeeded")
        self.fake.stream = lambda *a, **kw: iter([CodexEvent("agent.delta", message="partial")])
        self.post("@Theo @Dana halo")
        with self.assertRaises(Paused):
            self.pool.reply("two", "umum", "qa-001", "hi", print)
        self.assertEqual(len(self.manager.snapshot()["attempts"]), 3)
