"""Offline coverage for momentum/observation.py guard and fail-closed branches (tests only).

Paper only. Every broker response comes from the in-memory PaperFake/FakeVenue
transports, every clock is pinned to the fake venue, scheduler waits are
replaced so nothing sleeps, and no socket, key or real order is involved.
"""
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from momentum import observation
from momentum.activities import ActivityImportError
from momentum.alpaca import PaperDisabled
from momentum.journal import Journal
from momentum.observation import ObservationError, StockPaperClient
from observer_fixtures import offline_observation_worker
from test_paper_trading_release import PaperFake, _mutations
from worker_fakes import armed_config

ACCOUNT = "11111111-1111-4111-8111-111111111111"
WINDOW_START = "2026-10-16T00:00:00Z"
WINDOW_END = "2026-10-16T14:00:00Z"


def _never(*_args, **_kwargs):
    raise AssertionError("the offline transport must not be reached")


class _Builder:
    def __init__(self, venue):
        self.venue = venue

    def build_watchlist(self):
        return [self.venue.snapshot()]


class _CryptoWatch:
    def collect(self):
        return {"rows": []}


class _DayTrade:
    """Stand-in day-trade session: cycle and scan summary fail, status is fixed."""

    def __init__(self, journal):
        self.journal = journal
        self.advisor = None

    def cycle(self, **_kwargs):
        raise RuntimeError("FAKE day-trade failure")

    def status(self):
        return {"profile": "fake", "active": True, "blockers": ["b"], "errors": ["e"] * 12,
                "entry_blockers": ["x"], "candle_decisions": 2}

    def scan_summary(self):
        raise RuntimeError("FAKE scan failure")


def _armed(directory, **changes):
    cfg = armed_config(directory)
    if changes:
        cfg = replace(cfg, **changes)
        cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
    return cfg


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.directory = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def serve_paper(self, cfg=None, **kwargs):
        cfg = cfg or _armed(self.directory)
        venue = PaperFake(cfg)
        journal = Journal(cfg.db_path, sample_seconds=0, min_free_bytes=0)
        client = StockPaperClient(cfg, transport=venue.request, clock=lambda: venue.now)
        worker = offline_observation_worker(
            cfg, provider=client, journal=journal, snapshot_builder=_Builder(venue),
            clock=lambda: venue.now, stock_execution=True, publisher=kwargs.pop("publisher", None),
            session_ledger_factory=lambda: venue.ledger(), **kwargs)
        return worker, venue


class StockPaperClientGuardTests(_Base):
    def test_reads_require_paper_mode_credentials_and_a_running_process(self):
        cfg = armed_config(self.directory)
        for bad in (replace(cfg, api_key=""), replace(cfg, api_secret="")):
            with self.assertRaises(PaperDisabled) as caught:
                StockPaperClient(bad, transport=_never)._enabled()
            self.assertIn("paper mode and server credentials", str(caught.exception))
        client = StockPaperClient(cfg, transport=_never)
        client._enabled()
        client.stop_event.set()
        with self.assertRaises(PaperDisabled) as caught:
            client._enabled()
        self.assertEqual(str(caught.exception), "Paper runtime is stopping")

    def test_mutations_require_the_flag_and_no_paper_blockers(self):
        cfg = armed_config(self.directory)
        off = StockPaperClient(replace(cfg, paper_enabled=False), transport=_never)
        with self.assertRaises(PaperDisabled) as caught:
            off._request("POST", "/v2/orders", payload={})
        self.assertEqual(str(caught.exception), "paper_trading_not_enabled")
        blocked_cfg = replace(cfg, paper_reviewed_config_hash="not-the-reviewed-hash")
        self.assertTrue(blocked_cfg.paper_blockers())
        blocked = StockPaperClient(blocked_cfg, transport=_never)
        for method in ("POST", "DELETE", "PATCH"):
            with self.assertRaises(PaperDisabled) as caught:
                blocked._request(method, "/v2/orders", payload={})
            self.assertTrue(str(caught.exception).startswith("Paper execution is blocked: "))


class AutoBaselineEdgeTests(_Base):
    def config(self):
        return SimpleNamespace(accounting_baseline_auto=True, accounting_baseline_path="",
                               db_path=str(Path(self.directory) / "journal.db"))

    @staticmethod
    def batch(**coverage):
        values = {"activity_pages_exhausted": True, "blockers": [], "environment": "paper",
                  "account_id": ACCOUNT, "window_start": WINDOW_START, "window_end": WINDOW_END}
        values.update(coverage)
        return SimpleNamespace(coverage=values, records=[], observations=[])

    @staticmethod
    def provider(positions=(), orders=()):
        return SimpleNamespace(positions=lambda: list(positions) if isinstance(positions, tuple) else positions,
                               open_orders=lambda: list(orders))

    def path(self):
        return Path(self.directory) / observation.AUTO_BASELINE_NAME

    def test_other_environment_or_account_is_not_proof(self):
        for change in ({"environment": "live"}, {"account_id": "22222222-2222-4222-8222-222222222222"}):
            self.assertIsNone(observation.auto_opening_baseline(
                self.config(), self.provider(), account_id=ACCOUNT, batch=self.batch(**change)))
        self.assertFalse(self.path().exists())

    def test_unreadable_creation_time_falls_back_to_the_flat_account_proof(self):
        value = observation.auto_opening_baseline(
            self.config(), self.provider(), account_id=ACCOUNT, batch=self.batch(),
            broker_account={"created_at": "not-a-time", "id": ACCOUNT})
        self.assertEqual(value["opening_lots"], [])
        self.assertIn("0 us_equity positions", value["evidence"])
        self.assertTrue(self.path().exists())

    def test_non_list_positions_are_not_proof(self):
        provider = SimpleNamespace(positions=lambda: {"rows": []}, open_orders=lambda: [])
        self.assertIsNone(observation.auto_opening_baseline(
            self.config(), provider, account_id=ACCOUNT, batch=self.batch()))
        self.assertFalse(self.path().exists())

    def test_temporary_file_collision_returns_none_without_writing(self):
        tmp = self.path().with_name(self.path().name + ".tmp")
        tmp.mkdir()  # open(..., "x") fails and the cleanup unlink fails too
        self.assertIsNone(observation.auto_opening_baseline(
            self.config(), self.provider(), account_id=ACCOUNT, batch=self.batch()))
        self.assertFalse(self.path().exists())
        self.assertTrue(tmp.is_dir())

    def test_written_proof_that_cannot_be_read_back_is_unproven(self):
        with patch.object(observation, "_baseline",
                          side_effect=ObservationError("accounting_baseline_invalid_or_mismatched")):
            self.assertIsNone(observation.auto_opening_baseline(
                self.config(), self.provider(), account_id=ACCOUNT, batch=self.batch()))
        written = json.loads(self.path().read_text())
        self.assertEqual((written["account_id"], written["opening_lots"]), (ACCOUNT, []))


class HelperEdgeTests(unittest.TestCase):
    def test_strategy_summary_counts_first_rejection_reason_only(self):
        session = {"decisions": [{"strategy": {"accepted": False, "reasons": ["spread_too_wide", "stale"]}},
                                 {"strategy": {"accepted": False, "reasons": ["spread_too_wide"]}},
                                 {"strategy": {"accepted": False, "reasons": []}},
                                 {"strategy": {"accepted": True}}, "not-a-row", {"strategy": "x"}],
                   "errors": ["b", "a", "a"]}
        builder = SimpleNamespace(last_error="KeyError", last_prepare_error=None)
        summary = observation._strategy_summary(session, snapshots_requested=True, builder=builder,
                                                checked_at="2026-10-16T13:35:05+00:00")
        self.assertEqual(summary["top_rejections"], {"spread_too_wide": 2})
        self.assertEqual((summary["symbols_evaluated"], summary["setups_accepted"]), (6, 1))
        self.assertEqual(summary["session_errors"], ["a", "b"])
        self.assertEqual(summary["snapshot_error"], "KeyError")

    def test_fail_soft_builder_passes_chart_bars_through(self):
        inner = SimpleNamespace(chart_bars=lambda symbol, limit: [symbol, limit])
        self.assertEqual(observation._FailSoftSnapshotBuilder(inner).chart_bars("DEMO-A", 5), ["DEMO-A", 5])
        self.assertEqual(observation._FailSoftSnapshotBuilder(inner).chart_bars("DEMO-A"), ["DEMO-A", 60])


class ServePaperWorkerEdgeTests(_Base):
    def test_refused_paper_host_is_recorded_and_execution_never_arms(self):
        with patch("momentum.alpaca.assert_paper_broker_url", side_effect=PaperDisabled("FAKE host refused")):
            worker, venue = self.serve_paper()
        self.assertIsNone(worker.broker_url)
        self.assertEqual(worker.broker_url_error, "FAKE host refused")
        with worker:
            result = worker.cycle()
        self.assertFalse(result["execution_enabled"])
        self.assertFalse(result["paper_execution_active"])
        self.assertEqual(_mutations(venue), [])

    def test_accounting_failures_become_ledger_blockers_in_serve_paper(self):
        cases = [(ActivityImportError("activity_page_invalid"), "activity_page_invalid"),
                 (ObservationError("anything"), "accounting_baseline_invalid_or_mismatched"),
                 (RuntimeError("FAKE"), "session_ledger_unavailable")]
        worker, venue = self.serve_paper()
        worker._session_ledger_factory = None
        with worker:
            for exc, reason in cases:
                with patch.object(worker, "_accounting", side_effect=exc):
                    result = worker.cycle()
                venue.advance(1)
                self.assertIsNone(result["error_code"], result)
                self.assertIsNone(result["accounting_import"])
                self.assertIn(reason, result["blockers"])
                self.assertFalse(result["paper_execution_active"])
        self.assertEqual(_mutations(venue), [])

    def test_failed_day_trade_cycle_is_isolated_and_status_tolerates_scan_errors(self):
        worker, venue = self.serve_paper(_armed(self.directory, paper_enabled=False))
        worker.day_trade = _DayTrade(worker.journal)
        with worker:
            result = worker.cycle()
            status = worker.execution_status()
        self.assertEqual(result["day_trade"]["errors"], ["day_trade_cycle_failed"])
        self.assertIsNone(result["error_code"])
        day = status["day_trade_session"]
        self.assertIsNone(day["scan"])
        self.assertEqual((day["profile"], day["active"], len(day["errors"]), day["orders_submitted"]),
                         ("fake", True, 10, 0))
        self.assertEqual(_mutations(venue), [])

    def test_session_that_did_not_take_the_execute_request_marks_the_cycle_failed(self):
        worker, venue = self.serve_paper()
        fake_session = {"execute_requested": False, "errors": [], "decisions": [], "connected": True,
                        "broker_account_id": None, "broker_account_verified": None}
        with worker:
            with patch.object(worker.session, "cycle", return_value=fake_session) as cycle:
                result = worker.cycle()
        self.assertIs(cycle.call_args.kwargs["execute"], True)
        self.assertEqual(result["execution_reason"], "paper_cycle_failed")
        self.assertFalse(result["paper_execution_active"])
        self.assertIn("paper_cycle_failed", result["blockers"])
        self.assertEqual(_mutations(venue), [])

    def test_stage_failure_disarms_serve_paper_execution(self):
        worker, venue = self.serve_paper()
        with worker:
            with patch.object(worker, "_snapshots", side_effect=RuntimeError("FAKE quotes")):
                result = worker.cycle()
        self.assertEqual(result["error_code"], "market_observation_failed")
        self.assertEqual(result["execution_reason"], "market_observation_failed")
        self.assertFalse(result["execution_enabled"])
        self.assertFalse(worker.paper_execution_active)
        self.assertEqual(_mutations(venue), [])

    def test_command_poll_failure_after_evaluation_disarms_serve_paper(self):
        worker, venue = self.serve_paper(_armed(self.directory, paper_enabled=False))
        with worker:
            with patch.object(worker, "_commands", side_effect=[[], RuntimeError("FAKE poll")]):
                result = worker.cycle()
        self.assertEqual(result["error_code"], "command_dispatch_failed")
        self.assertEqual(result["command_dispatch_error"]["poll"], "after_evaluation")
        self.assertEqual((result["execution_reason"], result["paper_execution_active"], result["execution_enabled"]),
                         ("command_dispatch_failed", False, False))
        self.assertNotIn("resume_requests", result)
        self.assertEqual(_mutations(venue), [])

    def test_crypto_sanitizer_runtime_failure_drops_the_watch(self):
        worker, venue = self.serve_paper(_armed(self.directory, paper_enabled=False),
                                         crypto_collector=_CryptoWatch())
        with worker:
            with patch.object(worker, "_crypto_state", side_effect=RuntimeError("FAKE")):
                result = worker.cycle()
        self.assertIsNone(result["crypto_watch"])
        self.assertIn("crypto_watch_unavailable", result["blockers"])
        self.assertEqual(_mutations(venue), [])

    def test_unreadable_order_journal_keeps_the_last_order_count(self):
        worker, _venue = self.serve_paper()
        worker.orders_submitted = 4
        with patch.object(worker.journal, "events", side_effect=sqlite3.OperationalError("FAKE")):
            self.assertEqual(worker._acknowledged_stock_orders(), 4)


class ResumeAndCryptoHookTests(_Base):
    def worker(self, **changes):
        worker, venue = self.serve_paper(_armed(self.directory, paper_enabled=False, **changes))
        return worker, venue

    def test_crypto_exit_resume_takes_priority_while_halted(self):
        calls = []

        class Publisher:
            def process_crypto_exit_resumes(self, journal, precheck):
                calls.append("exits")
                return [("exit-1", "exits_resumed")]

            def process_resumes(self, journal, precheck):
                calls.append("full")
                return [("full-1", "checked")]

        worker, _venue = self.worker()
        worker.publisher = Publisher()
        self.assertEqual(worker._resumes(broker_verified=True, halt_seen=False),
                         [{"id": "full-1", "outcome": "checked"}])
        worker.journal.set_kill_switch(True, "fixture halt", request_id="halt-1")
        self.assertEqual(worker._resumes(broker_verified=True, halt_seen=False),
                         [{"id": "exit-1", "outcome": "exits_resumed"}])
        self.assertEqual(calls, ["full", "exits"])

    def test_resume_channel_error_is_reported_without_detail(self):
        worker, _venue = self.worker()
        worker.publisher = SimpleNamespace(process_resumes=lambda journal, precheck: 1 / 0)
        self.assertEqual(worker._resumes(broker_verified=True, halt_seen=False),
                         [{"id": None, "outcome": "resume_channel_unavailable"}])

    def test_crypto_state_of_nothing_is_nothing(self):
        worker, _venue = self.worker()
        self.assertIsNone(worker._crypto_state(None, now=worker.clock()))

    def test_crypto_hook_runs_exits_only_when_permitted_and_fails_closed(self):
        worker, _venue = self.worker(crypto_watchlist=("BTC/USD",), crypto_paper_execution_enabled=True)
        seen = []

        class Loop:
            universe = None

            def cycle(self, watch, exits_only=False):
                seen.append(exits_only)
                return {"enabled": True, "exits_only": exits_only}

        worker._crypto_paper_loop = Loop()
        with patch.object(observation, "crypto_exits_permitted", return_value=True):
            self.assertEqual(worker._maybe_crypto_paper({"rows": []}), {"enabled": True, "exits_only": True})
        self.assertEqual(seen, [True])
        worker._crypto_paper_loop = SimpleNamespace(cycle=lambda watch: 1 / 0)
        failed = worker._maybe_crypto_paper({"rows": []})
        self.assertEqual(failed["skipped"], "crypto_paper_cycle_failed")
        self.assertEqual((failed["orders_submitted"], failed["live_execution_supported"]), (0, False))


class SchedulerErrorTests(_Base):
    def test_unbounded_run_records_each_fault_and_keeps_going(self):
        worker, venue = self.serve_paper(_armed(self.directory, paper_enabled=False))
        faults = [sqlite3.OperationalError("database or disk is full"), ObservationError("fake_code"),
                  OSError("FAKE /secret/path")]
        recorded, waits = [], []

        def cycle():
            raise faults[len(recorded)]

        def wait(delay):
            recorded.append(worker._loop_error)
            waits.append(delay)
            if len(recorded) == len(faults):
                worker.stop_event.set()

        with worker:
            worker.cycle = cycle
            worker.stop_event.wait = wait
            self.assertEqual(worker.run(elapsed_clock=lambda: 0.0), 0)
        self.assertEqual(recorded, ["journal_volume_full_grow_the_disk_or_free_space", "fake_code",
                                    "observation_cycle_failed"])
        self.assertTrue(all(delay >= 1.0 for delay in waits))
        self.assertEqual(_mutations(venue), [])

    def test_bounded_run_re_raises_the_fault(self):
        worker, _venue = self.serve_paper(_armed(self.directory, paper_enabled=False))
        with worker:
            worker.cycle = lambda: (_ for _ in ()).throw(OSError("FAKE"))
            worker.stop_event.wait = lambda delay: self.fail("bounded runs must not wait after a fault")
            with self.assertRaises(OSError):
                worker.run(max_cycles=1)
        self.assertEqual(worker._loop_error, "observation_cycle_failed")


if __name__ == "__main__":
    unittest.main()
