import unittest

from nexus_lab.sanitizer import sanitize, sanitize_data


class SanitizerTests(unittest.TestCase):
    def test_redacts_credentials_in_text(self):
        for example in [
            "Bearer confidential.x-z/0+=",
            "authorization: Bearer confidential",
            "sk-proj-confidential_2",
            "gho_confidential", "ghp_confidential", "github_pat_confidential_1",
            "X-Antigravity-CSRF-Token: confidential",
            "ANTIGRAVITY_CSRF_TOKEN=confidential",
            'export OPENAI_API_KEY="my confidential value"',
            """{"x-antigravity-csrf-token": "confidential"}""",
            "$env:OPENAI_API_KEY = 'confidential'",
            "password=confidential&name=user",
        ]:
            with self.subTest(example=example):
                redacted = sanitize(example)
                self.assertNotIn("confidential", redacted)
                self.assertIn("[REDACTED]", redacted)
                self.assertEqual(sanitize(redacted), redacted)

    def test_structured_data(self):
        self.assertEqual(
            sanitize_data({"items": [{"OPENAI_API_KEY": "value"}, "Bearer hidden"], "n": 2}),
            {"items": [{"OPENAI_API_KEY": "[REDACTED]"}, "Bearer [REDACTED]"], "n": 2},
        )

    def test_keep_ordinary_text(self):
        text = "task-1 completed with 4 input_tokens"
        self.assertEqual(sanitize(text), text)
