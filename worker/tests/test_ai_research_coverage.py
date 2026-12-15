"""Daily research note edge cases. PAPER / RESEARCH ONLY, fully offline.

No Gemini and no sockets: GeminiClient is replaced by an in-memory fake class,
the API key is FAKE, and bars are invented. The note never places an order.
"""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from momentum import ai_research
from momentum.ai_advisor import AdvisorConfig
from test_ai_advisor import bars


class FakeGeminiClass:
    """Stands in for the GeminiClient class itself; never opens a socket."""

    instances = []

    def __init__(self, api_key, model, *, timeout):
        self.api_key, self.model, self.timeout = api_key, model, timeout
        self.calls = []
        FakeGeminiClass.instances.append(self)

    def generate(self, parts, *, system="", max_output_tokens=1024, **kw):
        self.calls.append({"parts": parts, "system": system, "max_output_tokens": max_output_tokens})
        return "AAPL drifted higher in a tight range."


class CleanNoteTests(unittest.TestCase):
    def test_non_text_note_is_refused(self):
        for value in (None, 12, b"note", ["note"]):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "^note_not_text$"):
                ai_research._clean_note(value)

    def test_non_text_reply_falls_back_to_rules_only(self):
        class Bytes:
            def generate(self, *a, **kw):
                return b"bytes are not a note"

        with tempfile.TemporaryDirectory() as d:
            result = ai_research.daily_research({"AAPL": bars(25)}, d,
                                                config=AdvisorConfig(enabled=True, api_key="FAKE_KEY"),
                                                client=Bytes())
        self.assertEqual((result["source"], result["ai_error"]), ("rules_only", "note_not_text"))


class ClientConstructionTests(unittest.TestCase):
    def test_client_is_built_from_config_with_a_15s_timeout_floor(self):
        FakeGeminiClass.instances.clear()
        cfg = AdvisorConfig(enabled=True, api_key="FAKE_KEY", timeout_seconds=6.0)
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ai_research, "GeminiClient", FakeGeminiClass):
            result = ai_research.daily_research({"AAPL": bars(25)}, d, config=cfg)
        self.assertEqual(len(FakeGeminiClass.instances), 1)
        client = FakeGeminiClass.instances[0]
        self.assertEqual((client.api_key, client.model, client.timeout), ("FAKE_KEY", cfg.model, 15.0))
        self.assertEqual(client.calls[0]["system"], ai_research.RESEARCH_PROMPT)
        self.assertEqual(result["source"], "gemini:" + cfg.model)
        self.assertEqual(result["note"], "AAPL drifted higher in a tight range.")

    def test_disabled_or_keyless_config_never_builds_a_client(self):
        FakeGeminiClass.instances.clear()
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ai_research, "GeminiClient", FakeGeminiClass):
            off = ai_research.daily_research({"AAPL": bars(25)}, d, config=AdvisorConfig(api_key="FAKE_KEY"))
            keyless = ai_research.daily_research({"AAPL": bars(25)}, d, config=AdvisorConfig(enabled=True))
        self.assertEqual(FakeGeminiClass.instances, [])
        self.assertEqual((off["source"], keyless["source"]), ("rules_only", "rules_only"))


class CliConfigTests(unittest.TestCase):
    def test_invalid_advisor_env_is_ignored_and_note_is_rules_only(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AI_", "GEMINI_"))}
        env.update({"AI_ADVISOR_ENABLED": "true", "AI_ADVISOR_MODE": "live_please", "GEMINI_API_KEY": "FAKE_KEY"})
        FakeGeminiClass.instances.clear()
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "bars.json"
            src.write_text(json.dumps({"AAPL": bars(25)}), encoding="utf-8")
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch.object(ai_research, "GeminiClient", FakeGeminiClass), \
                    redirect_stdout(out), redirect_stderr(err):
                code = ai_research.main(["--bars-file", str(src), "--out-dir", str(Path(d) / "out")])
        self.assertEqual(code, 0)
        self.assertIn("AI advisor configuration ignored", err.getvalue())
        self.assertNotIn("FAKE_KEY", err.getvalue() + out.getvalue())
        self.assertEqual(json.loads(out.getvalue())["source"], "rules_only")
        self.assertEqual(FakeGeminiClass.instances, [])


if __name__ == "__main__":
    unittest.main()
