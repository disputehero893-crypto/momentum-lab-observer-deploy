"""serve-paper builds real large-cap strategy snapshots (Nov 27 zero-trade fix). Offline only.

Before this fix ObservationWorker passed ``snapshots=[]`` to the large-cap
session in serve-paper unless a test injected a builder, so production never
evaluated a symbol (``no_current_snapshots`` + ``strategy_inputs_unavailable``
every cycle). Tests always injected a builder, which is why it was not caught.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import os
import sqlite3
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from momentum.alpaca import BrokerError, parse_time
from momentum.data import SnapshotBuilder
from momentum.day_trade_session import DayTradeEquitySession
from momentum.journal import Journal
from momentum.market_observation import market_watch_from_snapshots
from momentum.models import NY
from momentum.observation import ObservationWorker, StockPaperClient, _FailSoftSnapshotBuilder
from momentum.risk import RiskConfig, RiskManager
from momentum.server import Application
from momentum.strategy import evaluate_setup, load_strategy
from test_liquid_iex_v2 import msft_lab_holdout_snapshot
from test_paper_trading_release import PaperFake, _mutations
from worker_fakes import armed_config


class _Builder:
    """Stands in for SnapshotBuilder *after* construction (not injected)."""

    def __init__(self, venue, *, fail_build=False, fail_prepare=False):
        self.venue = venue
        self.prepared = 0
        self.built = 0
        self.fail_build = fail_build
        self.fail_prepare = fail_prepare

    def prepare(self):
        self.prepared += 1
        if self.fail_prepare:
            raise BrokerError("history unavailable")

    def build_watchlist(self):
        self.built += 1
        if self.fail_build:
            raise BrokerError("quotes unavailable")
        return [self.venue.snapshot()]

    def chart_bars(self, symbol, limit=60):
        return []


class _Collector:
    def __init__(self, venue, cfg):
        self.venue, self.cfg = venue, cfg

    def collect(self):
        return market_watch_from_snapshots([self.venue.snapshot()], allowed_symbols=self.cfg.watchlist,
                                           feed=self.cfg.data_feed, now=self.venue.now,
                                           max_age_seconds=self.cfg.quote_max_age_seconds)


def _worker(cfg, venue, builder, *, stock_execution=True):
    journal = Journal(cfg.db_path, sample_seconds=0, min_free_bytes=0)
    client = StockPaperClient(cfg, transport=venue.request, clock=lambda: venue.now)
    worker = ObservationWorker(cfg, provider=client, journal=journal, clock=lambda: venue.now,
                               stock_execution=stock_execution,
                               session_ledger_factory=lambda: venue.ledger())
    # Production construction (no injected builder), then swap the network
    # builder for an offline one on both references.
    worker.builder = builder
    if worker._strategy_builder is not None:
        worker._strategy_builder.builder = builder
    worker.market_collector = _Collector(venue, cfg)
    worker.history_collector = None
    return worker, journal


class ServePaperStrategySnapshotTests(unittest.TestCase):
    def test_production_construction_uses_fail_soft_session_builder(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = PaperFake(cfg)
            client = StockPaperClient(cfg, transport=venue.request, clock=lambda: venue.now)
            paper = ObservationWorker(cfg, provider=client, clock=lambda: venue.now, stock_execution=True)
            self.assertIsInstance(paper._strategy_builder, _FailSoftSnapshotBuilder)
            self.assertIs(paper.session.builder, paper._strategy_builder)
            self.assertIsInstance(paper.builder, SnapshotBuilder)
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = PaperFake(cfg)
            observe = ObservationWorker(cfg, provider=venue.client, clock=lambda: venue.now)
            self.assertIsNone(observe._strategy_builder)  # serve-observe unchanged

    def test_regular_session_builds_snapshots_and_can_submit_a_paper_entry(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = PaperFake(cfg)
            builder = _Builder(venue)
            worker, journal = _worker(cfg, venue, builder)
            with patch.object(ObservationWorker, "_regular_session_open", return_value=True):
                with worker:
                    result = worker.cycle()
            self.assertEqual(builder.prepared, 1)
            self.assertEqual(builder.built, 1)  # built inside the session, after reconciliation
            self.assertNotIn("strategy_inputs_unavailable", result["blockers"])
            self.assertNotIn("no_current_snapshots", result["blockers"])
            self.assertEqual(result["execution_reason"], "paper_gates_open")
            self.assertTrue(result["paper_execution_active"])
            posts = [c for c in _mutations(venue) if c["method"] == "POST"]
            self.assertEqual(len(posts), 1, result["session"].get("errors"))
            self.assertIn("paper-api.alpaca.markets", posts[0]["url"])
            status = worker.execution_status()["stock_strategy"]
            self.assertTrue(status["snapshots_requested"])
            self.assertEqual(status["symbols_evaluated"], 1)
            self.assertEqual(status["setups_accepted"], 1)
            self.assertIsNone(status["snapshot_error"])
            health = Application(cfg, paper_worker=worker, observation_worker=worker).health()
            self.assertEqual(health["stock_strategy"]["symbols_evaluated"], 1)
            self.assertFalse(health["live_execution_supported"])
            self.assertTrue(health["live_execution_locked"])

    def test_closed_session_makes_no_strategy_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = PaperFake(cfg)
            builder = _Builder(venue)
            worker, _journal = _worker(cfg, venue, builder)
            watch = worker.market_collector.collect()
            watch["session"]["status"] = "closed"
            worker._session_ledger_factory = None
            with patch.object(worker.market_collector, "collect", return_value=watch), worker:
                result = worker.cycle()
            self.assertEqual((builder.prepared, builder.built), (0, 0))
            self.assertIn("strategy_idle_regular_session_closed", result["blockers"])
            self.assertNotIn("strategy_inputs_unavailable", result["blockers"])
            health = worker.execution_status()["stock_strategy"]
            self.assertEqual(health["session_errors"], ["strategy_idle_regular_session_closed"])
            self.assertFalse(health["snapshots_requested"])
            self.assertEqual(_mutations(venue), [])

    def test_unavailable_calendar_is_distinct_from_a_closed_session(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = PaperFake(cfg)
            builder = _Builder(venue)
            worker, _journal = _worker(cfg, venue, builder)
            with worker:
                result = worker.cycle()
            self.assertEqual((builder.prepared, builder.built), (0, 0))
            self.assertEqual(result["session"]["errors"], ["strategy_calendar_unavailable"])
            self.assertEqual(_mutations(venue), [])

    def test_build_failure_fails_closed_but_keeps_reconciliation(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = PaperFake(cfg)
            builder = _Builder(venue, fail_prepare=True, fail_build=True)
            worker, _journal = _worker(cfg, venue, builder)
            with patch.object(ObservationWorker, "_regular_session_open", return_value=True):
                with worker:
                    result = worker.cycle()
            self.assertIn("strategy_snapshot_build_failed", result["blockers"])
            self.assertIn("no_current_snapshots", result["blockers"])
            self.assertEqual(result["strategy_snapshot_error"], "BrokerError")
            self.assertEqual((builder.prepared, builder.built), (1, 1))
            self.assertTrue(result["session"]["connected"])  # reconciliation still ran
            self.assertEqual(_mutations(venue), [])

    def test_prepare_failure_retries_with_fresh_session_build(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = PaperFake(cfg)
            builder = _Builder(venue, fail_prepare=True)
            worker, _journal = _worker(cfg, venue, builder)
            with patch.object(ObservationWorker, "_regular_session_open", return_value=True):
                with worker:
                    result = worker.cycle()
            self.assertEqual(builder.built, 1)
            self.assertNotIn("strategy_inputs_unavailable", result["blockers"])
            self.assertEqual(worker.execution_status()["stock_strategy"]["prepare_error"], "BrokerError")
            self.assertEqual(len(_mutations(venue)), 1)

    def test_kill_switch_still_blocks_entries_with_real_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = PaperFake(cfg)
            builder = _Builder(venue)
            worker, journal = _worker(cfg, venue, builder)
            with patch.object(ObservationWorker, "_regular_session_open", return_value=True):
                with worker:
                    journal.set_kill_switch(True, "test halt", request_id="halt-snap")
                    result = worker.cycle()
            self.assertEqual(result["execution_reason"], "kill_switch_latched")
            self.assertEqual(_mutations(venue), [])

    def test_unreviewed_hash_still_blocks_entries_with_real_snapshots(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), paper_reviewed_config_hash="not-reviewed")
            venue = PaperFake(cfg)
            builder = _Builder(venue)
            worker, _journal = _worker(cfg, venue, builder)
            with patch.object(ObservationWorker, "_regular_session_open", return_value=True):
                with worker:
                    result = worker.cycle()
            self.assertEqual(result["execution_reason"], "exact_paper_configuration_not_reviewed")
            self.assertEqual(_mutations(venue), [])


NOW = datetime(2026, 11, 30, 15, 0, 30, tzinfo=timezone.utc)  # Mon 10:00:30 ET


class _Client:
    def __init__(self):
        today = NOW.astimezone(NY).date()
        days, d = [], today
        while len(days) < 30:
            d -= timedelta(days=1)
            if d.weekday() < 5:
                days.append(d.isoformat())
        self.records = [{"date": x} for x in sorted(days)] + [{"date": today.isoformat()}]
        self.ranges = []

    def calendar(self, start, end):
        return self.records

    def bars(self, symbol, start, end):
        self.ranges.append((symbol, start, end))
        prior = self.records[-2]["date"]
        return [{"t": prior + "T14:00:00Z", "o": 1, "h": 1, "l": 1, "c": 1, "v": 40},
                {"t": "2026-11-30T14:58:00Z", "o": 1, "h": 2, "l": 1, "c": 2, "v": 100}]

    def snapshots(self, symbols):
        return {}


class SnapshotBuilderIncrementalTests(unittest.TestCase):
    def _config(self, directory, *, metadata=True, overrides=None):
        path = os.path.join(directory, "meta.json")
        if metadata:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({}, fh)
        return SimpleNamespace(watchlist=("AAPL",), data_feed="iex", metadata_path=path,
                               strategy_overrides=overrides or {})

    def test_prior_sessions_fetched_once_per_day_today_each_minute(self):
        with tempfile.TemporaryDirectory() as directory:
            client = _Client()
            clock = [NOW]
            builder = SnapshotBuilder(client, self._config(directory), clock=lambda: clock[0])
            builder.prepare()
            first = builder.build_watchlist()
            self.assertEqual(len(client.ranges), 2)  # prior page + today's page, then cache
            clock[0] = NOW + timedelta(minutes=1)
            builder.build_watchlist()
            self.assertEqual(len(client.ranges), 3)  # only today's bars re-read
            midnight = datetime(2026, 11, 30, tzinfo=NY).astimezone(timezone.utc)
            self.assertTrue(client.ranges[-1][1].startswith(midnight.isoformat()[:19]))
            # Out-of-range rows are filtered, never double counted.
            self.assertEqual(first[0]["rvol"]["current_volume"], "100")
            self.assertEqual(len(first[0]["rvol"]["history"]), 1)

    def test_quote_and_prior_sessions_make_a_v2_setup_without_fixture_medians(self):
        fixture = msft_lab_holdout_snapshot()
        now = parse_time(fixture["now"])
        history = [
            {"t": day + "T11:12:00-04:00", "v": 2000}
            for day in fixture["rvol"]["prior_sessions"]
        ]
        recent = [
            {"t": row["start"], "o": row["open"], "h": row["high"], "l": row["low"],
             "c": row["close"], "v": row["volume"]}
            for row in fixture["bars"]
        ]
        with tempfile.TemporaryDirectory() as directory:
            config = self._config(directory)
            config.watchlist = ("MSFT",)
            quote = {"bp": "397.72", "ap": "397.90", "t": now.isoformat()}
            client = SimpleNamespace(
                calendar=lambda start, end: [
                    {"date": day} for day in fixture["rvol"]["prior_sessions"] + [fixture["session"]["date"]]
                ],
                bars=lambda symbol, start, end: recent if start.startswith("2026-07-28") else history,
                snapshots=lambda symbols: {"MSFT": {"latestQuote": quote,
                    "latestTrade": {"p": "397.90", "t": now.isoformat()}, "prevDailyBar": {"c": "390"}}},
            )
            builder = SnapshotBuilder(client, config, clock=lambda: now)
            snapshot, = builder.build_watchlist()
            self.assertEqual(snapshot["same_clock_volume_median"]["medians"], {"11:12:00": "2000"})
            self.assertEqual(snapshot["quote"]["timestamp"], now.isoformat())
            strategy = load_strategy()
            setup = evaluate_setup(snapshot, strategy)
            self.assertTrue(setup.accepted, setup.to_dict())
            risk = RiskConfig.for_stock_strategy(strategy, {})
            self.assertEqual((risk.per_trade_risk, risk.max_daily_loss, risk.max_notional),
                             (Decimal("25"), Decimal("75"), Decimal("1000")))
            account = {"mode": "paper", "session_date": fixture["session"]["date"], "as_of": now.isoformat(),
                       "equity": 10000, "buying_power": 10000, "realized_pnl": 0, "fees": 0,
                       "unrealized_pnl": 0, "position_qty": 0, "open_order_qty": 0}
            self.assertTrue(RiskManager(risk).assess(setup.intent, account, snapshot["quote"], now,
                                                    connected=True, reconciled=True).accepted)
            quote["bp"] = "397.60"
            snap_too_wide, = builder.build_watchlist()
            self.assertEqual(evaluate_setup(snap_too_wide, load_strategy()).reasons, ("spread_too_wide",))

    def test_missing_metadata_is_empty_for_liquid_preset_but_blocks_float_catalyst(self):
        with tempfile.TemporaryDirectory() as directory:
            out = SnapshotBuilder(_Client(), self._config(directory, metadata=False),
                                  clock=lambda: NOW).build_watchlist()
            self.assertEqual(out[0]["facts"], {})
        with tempfile.TemporaryDirectory() as directory:
            cfg = self._config(directory, metadata=False)
            with patch.object(SnapshotBuilder, "_requires_float_catalyst", return_value=True):
                with self.assertRaises(BrokerError):
                    SnapshotBuilder(_Client(), cfg, clock=lambda: NOW).build_watchlist()

    def test_corrupt_metadata_still_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = self._config(directory)
            with open(cfg.metadata_path, "w", encoding="utf-8") as fh:
                fh.write("{not json")
            with self.assertRaises(BrokerError):
                SnapshotBuilder(_Client(), cfg, clock=lambda: NOW).build_watchlist()


class DayTradeScanSummaryTests(unittest.TestCase):
    def test_summary_has_counts_and_codes_only(self):
        engine = SimpleNamespace(
            scan_log={"AAA": {"passed": False, "reasons": ["float_unknown", "not_up_10pct"]},
                      "BBB": {"passed": False, "reasons": ["not_up_10pct"]},
                      "CCC": {"passed": True, "reasons": []}},
            candidates={"CCC": object()},
            providers=SimpleNamespace(gainers_scanner=SimpleNamespace(
                status=lambda: {"last_skip": "movers_stale_or_premarket", "last_error": None, "calls": 3})))
        session = DayTradeEquitySession.__new__(DayTradeEquitySession)
        session.engine = engine
        session._last_scan = NOW
        summary = session.scan_summary()
        self.assertEqual(summary["scanned_symbols"], 3)
        self.assertEqual(summary["candidates"], 1)
        self.assertEqual(summary["gate_rejections"], {"not_up_10pct": 2, "float_unknown": 1})
        self.assertEqual(summary["scanner"], {"last_skip": "movers_stale_or_premarket", "last_error": None})
        self.assertNotIn("AAA", json.dumps(summary))


class JournalEventTypeIndexTests(unittest.TestCase):
    def test_event_type_index_exists(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "j.sqlite3")
            Journal(path, sample_seconds=0, min_free_bytes=0)
            with sqlite3.connect(path) as db:
                names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
            self.assertIn("events_type", names)


if __name__ == "__main__":
    unittest.main()
