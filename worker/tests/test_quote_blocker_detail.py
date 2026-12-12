"""Per-symbol detail for the legacy current_same_feed_quotes_unavailable blocker.

PAPER TRADING ONLY. Every symbol, quote and timestamp is invented; providers are
in-memory fakes and no order is submitted. The legacy blocker string is
unchanged; the detail is display-only and does not gate entries.
"""
from datetime import datetime, timedelta, timezone
import tempfile
import unittest
from unittest.mock import patch

from momentum.market_observation import (SCHEMA_VERSION, SOURCE, market_data_evidence,
                                         market_watch_from_snapshots, sanitize_market_watch)
from momentum.paper_run_logging import PaperRunLogger
from momentum import paper_run_hooks
from momentum.quote_blocker_detail import BLOCKER, NOTE, SYMBOL_CAP, quote_blocker_detail
from momentum.server import Application
from test_worker_observation import Fixture

NOW = datetime(2026, 10, 16, 14, 0, 0, tzinfo=timezone.utc)


def stamp(seconds_ago):
    return (NOW - timedelta(seconds=seconds_ago)).isoformat().replace("+00:00", "Z")


def row(symbol, *, age=0.5, receipt_age=0.2, feed="iex", bid="10", ask="10.01"):
    return {"symbol": symbol, "feed": feed, "bid": bid, "ask": ask,
            "source_at": stamp(age), "received_at": stamp(receipt_age)}


def watch(rows, symbols, *, max_age=2):
    envelope = {"schema_version": SCHEMA_VERSION, "source": SOURCE, "feed": "iex",
                "collected_at": stamp(0.1), "rows": rows}
    return sanitize_market_watch(envelope, allowed_symbols=symbols, feed="iex", now=NOW,
                                 max_age_seconds=max_age)


class QuoteBlockerDetailTests(unittest.TestCase):
    def test_stale_symbol_is_listed_with_age(self):
        value = watch([row("AAA"), row("BBB", age=9, receipt_age=8)], ("AAA", "BBB"))
        self.assertFalse(market_data_evidence(value)["verified"])
        detail = quote_blocker_detail(value)
        self.assertEqual(detail["stale_symbols"], ["BBB"])
        self.assertEqual(detail["missing_symbols"], [])
        self.assertEqual(detail["invalid_symbols"], [])
        self.assertAlmostEqual(detail["stale_quote_ages"]["BBB"]["quote_age_seconds"], 8.9, places=3)
        self.assertAlmostEqual(detail["stale_quote_ages"]["BBB"]["receipt_age_seconds"], 7.9, places=3)
        self.assertEqual(detail["counts"], {"rows": 2, "fresh": 1, "stale": 1, "missing": 0, "invalid": 0})
        self.assertEqual(detail["feed"], "iex")
        self.assertEqual(detail["max_age_seconds"], 2.0)

    def test_missing_symbol_is_listed_with_code(self):
        value = watch([row("AAA")], ("AAA", "CCC"))
        detail = quote_blocker_detail(value)
        self.assertEqual(detail["missing_symbols"], ["CCC"])
        self.assertEqual(detail["symbol_error_codes"], {"CCC": "symbol_missing"})
        self.assertEqual(detail["stale_symbols"], [])

    def test_feed_mismatch_and_bad_quote_are_invalid(self):
        value = watch([row("AAA", feed="sip"), row("BBB", bid="11", ask="10")], ("AAA", "BBB"))
        detail = quote_blocker_detail(value)
        self.assertEqual(detail["invalid_symbols"], ["AAA", "BBB"])
        self.assertEqual(detail["symbol_error_codes"], {"AAA": "symbol_invalid", "BBB": "quote_invalid"})

    def test_injected_snapshot_without_quote_is_missing(self):
        value = market_watch_from_snapshots([{"symbol": "AAA"}], allowed_symbols=("AAA",), feed="iex",
                                            now=NOW, max_age_seconds=2)
        detail = quote_blocker_detail(value)
        self.assertEqual(detail["missing_symbols"], ["AAA"])

    def test_verified_data_has_no_detail(self):
        value = watch([row("AAA"), row("BBB")], ("AAA", "BBB"))
        self.assertTrue(market_data_evidence(value)["verified"])
        self.assertIsNone(quote_blocker_detail(value))

    def test_no_rows_is_reported_not_raised(self):
        for value in (watch([], ()), None, {"rows": "junk"}, {"collected_at": "nope", "rows": [None, 3]}):
            detail = quote_blocker_detail(value)
            self.assertEqual(detail["reason"], "no_quote_rows")
            self.assertEqual(detail["counts"]["rows"], 0)
            self.assertFalse(detail["gates_entries"])

    def test_gates_entries_false_and_note(self):
        detail = quote_blocker_detail(watch([], ("AAA",)))
        self.assertIs(detail["gates_entries"], False)
        self.assertEqual(detail["note"], NOTE)
        self.assertIn("does not gate", detail["note"])

    def test_symbol_lists_are_capped(self):
        rows = [{"symbol": "S%02d" % i, "status": "stale", "source_at": stamp(30), "received_at": stamp(30)}
                for i in range(40)]
        rows += [{"symbol": "M%02d" % i, "status": "missing", "error_code": "quote_missing"} for i in range(40)]
        rows += [{"symbol": "E%02d" % i, "status": "error", "error_code": "weird"} for i in range(40)]
        detail = quote_blocker_detail({"feed": "iex", "max_age_seconds": 2, "collected_at": stamp(0),
                                       "rows": rows})
        self.assertEqual(SYMBOL_CAP, 25)
        for key in ("stale_symbols", "missing_symbols", "invalid_symbols"):
            self.assertEqual(len(detail[key]), 25)
        self.assertEqual(len(detail["stale_quote_ages"]), 25)
        self.assertEqual(len(detail["symbol_error_codes"]), 50)
        self.assertEqual(detail["symbol_error_codes"]["E00"], "quote_invalid")
        self.assertEqual(detail["counts"]["stale"], 40)
        self.assertTrue(detail["truncated"])
        small = quote_blocker_detail({"rows": rows}, cap=3)
        self.assertEqual(small["stale_symbols"], ["S00", "S01", "S02"])


class CycleIntegrationTests(unittest.TestCase):
    def run_cycle(self, *, delay):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fixture = Fixture(directory.name)
        fixture.quote_delay = delay
        with fixture.worker() as worker:
            result = worker.cycle()
            state = worker.state()
        return fixture, result, state

    def test_stale_cycle_keeps_legacy_string_and_adds_detail(self):
        _, result, state = self.run_cycle(delay=30)
        self.assertIn(BLOCKER, result["blockers"])
        self.assertTrue(all(isinstance(code, str) for code in result["blockers"]))
        self.assertEqual(result["blockers"], sorted(set(result["blockers"])))
        detail = result["blocker_details"][BLOCKER]
        self.assertEqual(detail["stale_symbols"], ["DEMO-A"])
        self.assertIs(detail["gates_entries"], False)
        self.assertEqual(state["latest_cycle"]["blocker_details"][BLOCKER]["stale_symbols"], ["DEMO-A"])

    def test_blocker_is_not_passed_to_entry_paths(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fixture = Fixture(directory.name)
        fixture.quote_delay = 30
        with fixture.worker() as worker:
            real = worker.session.cycle
            seen = {}

            def spy(**kwargs):
                seen.update(kwargs)
                return real(**kwargs)
            with patch.object(worker.session, "cycle", side_effect=spy):
                result = worker.cycle()
        self.assertIn(BLOCKER, result["blockers"])
        self.assertIsNone(seen["market_skip_reason"])
        self.assertEqual(set(seen), {"snapshots", "session_ledger", "execute", "market_skip_reason", "market_close"})

    def test_fresh_cycle_has_no_blocker_and_no_detail(self):
        _, result, _ = self.run_cycle(delay=0)
        self.assertNotIn(BLOCKER, result["blockers"])
        self.assertNotIn("blocker_details", result)

    def test_journal_record_carries_detail_only_when_present(self):
        from momentum.observation import journal_observation_record
        self.assertNotIn("blocker_details", journal_observation_record({"blockers": []}))
        detail = {BLOCKER: {"stale_symbols": ["AAA"], "gates_entries": False}}
        self.assertEqual(journal_observation_record({"blockers": [BLOCKER], "blocker_details": detail})
                         ["blocker_details"], detail)

    def test_observe_readiness_exposes_detail_beside_launch_blockers(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        fixture = Fixture(directory.name)
        fixture.quote_delay = 30
        with fixture.worker() as worker:
            worker.cycle()
            ready = Application.readiness(type("App", (), {"paper_worker": None, "autopilot": None,
                "observation_worker": worker, "config": fixture.config, "journal_status": "writable",
                "startup_error": None, "control_state": lambda self: {}})())
        self.assertIn(BLOCKER, ready["launch_blockers"])
        self.assertEqual(ready["launch_blocker_details"][BLOCKER]["stale_symbols"], ["DEMO-A"])


class PaperEventsTests(unittest.TestCase):
    def test_record_cycle_attaches_context_only_to_detailed_blocker(self):
        calls = []

        class Logger:
            enabled = True
            run_key = "run-1"
            run_id = "run-id-1"

            def log_blocker(self, reason, **kwargs):
                calls.append((reason, kwargs))
                return True

            def __getattr__(self, name):
                return lambda *args, **kwargs: True

        class Worker:
            paper_run_logger = Logger()
            day_trade = None
            _paper_run_retry_at = None

        detail = {"stale_symbols": ["AAA"], "gates_entries": False}
        result = {"cycle_id": "c1", "completed_at": stamp(0), "blockers": [BLOCKER, "watchlist_missing"],
                  "blocker_details": {BLOCKER: detail}}
        worker = Worker()
        paper_run_hooks.record_cycle(worker, result)
        by_detail = {kw["detail"]: kw for _, kw in calls}
        self.assertEqual(set(by_detail), {BLOCKER, "watchlist_missing"})
        self.assertEqual(by_detail[BLOCKER]["context"], detail)
        self.assertNotIn("context", by_detail["watchlist_missing"])
        calls.clear()
        paper_run_hooks.record_cycle(worker, result)  # unchanged set: no new blocker rows
        self.assertEqual(calls, [])

    def test_logger_payload_includes_context(self):
        logger = PaperRunLogger.__new__(PaperRunLogger)
        captured = {}
        logger._require_run = lambda: None
        logger.run_key = "run-1"
        logger.append_event = lambda **kw: captured.update(kw) or True
        logger.clock = lambda: NOW
        self.assertTrue(logger.log_blocker("other", detail=BLOCKER, event_key="k1",
                                           context={"stale_symbols": ["AAA"], "gates_entries": False}))
        self.assertEqual(captured["payload"]["context"]["stale_symbols"], ["AAA"])
        self.assertEqual(captured["payload"]["mode"], "paper")
        logger.log_blocker("other", detail="x", event_key="k2")
        self.assertNotIn("context", captured["payload"])


if __name__ == "__main__":
    unittest.main()
