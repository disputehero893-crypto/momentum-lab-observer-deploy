"""AI chart advisor edge cases. PAPER ONLY, fully offline.

No Gemini and no sockets: the advisor gets the in-memory FakeGemini client from
test_ai_advisor, a synchronous executor, a FAKE API key and temp log folders.
The learning memory is a scripted in-memory object. Nothing here can place an
order: the advisor only returns signals and writes local JSON lines.
"""
from concurrent.futures import Future
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from momentum import trade_learning
from momentum.ai_advisor import AIAdvisor, AdvisorConfig
from test_ai_advisor import Clock, FakeGemini, ImmediateExecutor, advisor, bars


def config(directory, **overrides):
    settings = dict(enabled=True, api_key="FAKE_KEY", mode="cotrade", min_interval_seconds=0,
                    log_dir=str(Path(directory) / "ai"), analysis_interval_seconds=5)
    settings.update(overrides)
    return AdvisorConfig(**settings)


def lines(directory):
    path = Path(directory) / "ai" / "advisor_feedback.jsonl"
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


class Learning:
    """Scripted in-memory learning memory (no files, no network)."""

    def __init__(self, result=None, error=None, summary_error=None):
        self.result, self.error, self.summary_error = result, error, summary_error
        self.calls = []

    def record_decision(self, payload):
        self.calls.append(("record_decision", payload))
        if self.error:
            raise self.error
        return self.result

    record_confirmed_fills = record_decision
    record_accounting_snapshot = record_decision

    def summary(self, **kw):
        if self.summary_error:
            raise self.summary_error
        return {"trades": 0}


INTENT = {"setup_id": "setup-1", "symbol": "DEMO-A", "side": "buy", "entry_limit": "10.00",
          "stop_price": "9.80", "target_price": "10.40", "qty": 1, "observed_at": "2026-10-16T13:35:00Z",
          "reason": "first_pullback_breakout", "config_id": "c" * 64}


class ConstructionAndRestoreTests(unittest.TestCase):
    def test_learning_memory_failure_is_recorded_not_raised(self):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.object(trade_learning, "ExecutionLearningMemory", side_effect=OSError("disk")), \
                self.assertLogs("momentum.ai_advisor", "ERROR") as logs:
            adv = AIAdvisor(config(d, mode="paper_execute"), client=FakeGemini(), executor=ImmediateExecutor(),
                            paper_exploration_enabled=True, today=lambda: "2026-10-16")
        self.assertIsNone(adv.learning)
        self.assertEqual(adv.learning_error, "OSError")
        self.assertEqual(adv.learning_summary(), {"available": False, "reason": "OSError"})
        self.assertIn("Stock learning memory unavailable: OSError", logs.output[0])

    def test_restore_skips_unparseable_feedback_lines(self):
        with tempfile.TemporaryDirectory() as d:
            folder = Path(d) / "ai"
            folder.mkdir()
            good = {"type": "candidate", "setup_id": "s1", "source": "ai", "pattern": "flag",
                    "submitted": True, "ny_day": "2026-10-16"}
            (folder / "advisor_feedback.jsonl").write_text(
                "{not json\n" + json.dumps(good) + "\n[1, 2]\n", encoding="utf-8")
            adv = advisor(d)
        self.assertEqual(adv.ai_trades_today(), 1)
        self.assertEqual(adv._sources["s1"], {"source": "ai", "pattern": "flag"})


class ReadQueueTests(unittest.TestCase):
    def test_queue_failure_is_logged_and_returns_what_was_queued(self):
        with tempfile.TemporaryDirectory() as d:
            adv = advisor(d)
            with self.assertLogs("momentum.ai_advisor", "ERROR") as logs:
                queued = adv.start_reads([("DEMO-A", bars(30), {}), ("BROKEN",)])
        self.assertEqual(queued, ["DEMO-A"])
        self.assertIn("could not queue reads: ValueError", logs.output[0])

    def test_failed_future_becomes_an_internal_error_signal(self):
        with tempfile.TemporaryDirectory() as d:
            adv = advisor(d)
            future = Future()
            future.set_exception(RuntimeError("boom"))
            adv._inflight["DEMO-A"] = future
            adv._finish("DEMO-A", future)
            self.assertNotIn("DEMO-A", adv._inflight)
            signal, _ = adv._signals["DEMO-A"]
            self.assertEqual((signal.status, signal.reason), ("error", "internal_RuntimeError"))
            self.assertIsNone(adv.signal("DEMO-A"))
            self.assertEqual(lines(d)[-1]["reason"], "internal_RuntimeError")

    def test_save_charts_writes_the_png_next_to_the_feedback_log(self):
        with tempfile.TemporaryDirectory() as d:
            adv = advisor(d, save_charts=True)
            self.assertEqual(adv.start_reads([("DEMO-A", bars(30), {})]), ["DEMO-A"])
            charts = list((Path(d) / "ai" / "charts").glob("DEMO-A_*.png"))
            self.assertEqual(len(charts), 1)
            self.assertTrue(charts[0].read_bytes().startswith(b"\x89PNG"))


class CandidateLogTests(unittest.TestCase):
    def test_duplicate_and_post_submit_candidates_are_logged_once(self):
        with tempfile.TemporaryDirectory() as d:
            adv = advisor(d)
            adv.note_candidate("rules", INTENT, None, submitted=False, outcome="seen")
            adv.note_candidate("rules", INTENT, None, submitted=False, outcome="seen")
            adv.note_candidate("rules", INTENT, None, submitted=True, outcome="submitted")
            adv.note_candidate("rules", INTENT, None, submitted=True, outcome="submitted")
            adv.note_candidate("rules", INTENT, None, submitted=False, outcome="seen")
            outcomes = [r["outcome"] for r in lines(d) if r["type"] == "candidate"]
        self.assertEqual(outcomes, ["seen", "submitted"])

    def test_candidate_memory_is_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            adv = advisor(d)
            adv._candidates.update(f"old-{i}:False" for i in range(8192))
            adv.note_candidate("rules", INTENT, None, submitted=False, outcome="seen")
            self.assertEqual(adv._candidates, set())
            self.assertEqual(lines(d)[-1]["setup_id"], "setup-1")

    def test_candidate_logging_failure_is_swallowed(self):
        with tempfile.TemporaryDirectory() as d:
            adv = advisor(d)
            with self.assertLogs("momentum.ai_advisor", "WARNING") as logs:
                adv.note_candidate("rules", object(), None, submitted=False, outcome="seen")
            self.assertEqual(lines(d), [])
        self.assertIn("candidate not logged: AttributeError", logs.output[0])


class LearningWriteTests(unittest.TestCase):
    def build(self, d, learning):
        return AIAdvisor(config(d, mode="paper_execute"), client=FakeGemini(), executor=ImmediateExecutor(),
                         paper_exploration_enabled=True, learning=learning, monotonic=Clock(),
                         today=lambda: "2026-10-16")

    def test_rejected_evidence_is_flagged_and_then_cleared(self):
        with tempfile.TemporaryDirectory() as d:
            learning = Learning(result={"accepted": 0, "rejected": 2})
            adv = self.build(d, learning)
            with self.assertLogs("momentum.ai_advisor", "WARNING") as logs:
                self.assertEqual(adv.record_accounting_snapshot({"rows": []}), {"accepted": 0, "rejected": 2})
            self.assertEqual(adv.learning_error, "learning_evidence_rejected")
            self.assertEqual(adv.learning_last_ingestion, {"accepted": 0, "rejected": 2})
            self.assertIn("rejected incomplete or inconsistent evidence", logs.output[0])
            learning.result = {"accepted": 1, "rejected": 0}
            adv.record_confirmed_fills([])
            self.assertIsNone(adv.learning_error)
            summary = adv.learning_summary(symbol="DEMO-A")
            self.assertTrue(summary["available"])
            self.assertEqual(summary["last_ingestion"], {"accepted": 1, "rejected": 0})

    def test_write_failure_returns_none_and_is_reported(self):
        with tempfile.TemporaryDirectory() as d:
            adv = self.build(d, Learning(error=OSError("disk")))
            with self.assertLogs("momentum.ai_advisor", "ERROR") as logs:
                self.assertIsNone(adv.record_accounting_snapshot({"rows": []}))
            self.assertEqual(adv.learning_error, "OSError")
        self.assertIn("Stock learning write failed: OSError", logs.output[0])

    def test_summary_failure_reports_unavailable(self):
        with tempfile.TemporaryDirectory() as d:
            adv = self.build(d, Learning(summary_error=KeyError("x")))
            self.assertEqual(adv.learning_summary(symbol="DEMO-A"), {"available": False, "reason": "KeyError"})
            self.assertEqual(adv.learning_error, "KeyError")


class OutcomeAndCloseTests(unittest.TestCase):
    def test_outcome_memory_is_bounded(self):
        with tempfile.TemporaryDirectory() as d:
            adv = advisor(d)
            adv._outcomes.update((f"old-{i}", "0") for i in range(4096))
            ok = adv.record_outcome({"setup_id": "s9", "symbol": "DEMO-A", "entry_price": "10", "stop_price": "9.5"},
                                    {"limit_price": "11", "reason": "target", "exit_generation": 0})
            self.assertTrue(ok)
            self.assertEqual(adv._outcomes, set())
            self.assertEqual(lines(d)[-1]["r_multiple"], 2.0)

    def test_close_swallows_executor_shutdown_errors(self):
        class Broken:
            def shutdown(self, **kw):
                raise RuntimeError("shutdown failed")

        with tempfile.TemporaryDirectory() as d:
            adv = AIAdvisor(config(d), client=FakeGemini(), today=lambda: "2026-10-16")
            self.assertTrue(adv._own_executor)
            adv._executor = Broken()
            adv.close()
            self.assertIsNone(adv._executor)
            adv.close()  # idempotent


if __name__ == "__main__":
    unittest.main()
