"""Paper-only stock readiness through the actual worker path and fake transports."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import tempfile
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit

from momentum.activity_completeness import certify_import
from momentum.activities import fetch_activities
from momentum.day_trade_session import CANDLE_JOURNAL_EVENT, CANDLE_JOURNAL_RUN, DayTradeEquitySession, REQUESTED
from momentum.journal import Journal
from momentum.observation import ObservationWorker, StockPaperClient
from momentum.paper_run_hooks import record_candle_decisions
from momentum.paper_run_logging import PaperRunLogger, PaperRunLoggingError
from momentum.sec_float import SecOutstandingFloatProvider
from momentum.small_cap_candle_patterns_iex_v1 import PROFILE_ID

from test_activity_completeness import ACCOUNT, END, START, Provider, cfee, crypto_fill
from test_candle_patterns import FLAG, seq
from test_day_trade_session import PROVIDERS, SYM
from test_paper_trading_release import PaperFake
from test_sec_float import InMemorySec, UA
from test_stock_paper_exploration import Scanner, row
from worker_fakes import armed_config


class NoLargeCapSignal:
    def build_watchlist(self):
        return []


class MondayVenue(PaperFake):
    def __init__(self, cfg, candles, *, changed_rescan=False):
        super().__init__(cfg)
        self.now = candles[-1].end + timedelta(seconds=3)
        self.account_extra["created_at"] = (self.now - timedelta(days=1)).isoformat()
        self.candles = [{"t": bar.start.isoformat(), "o": str(bar.open), "h": str(bar.high),
                         "l": str(bar.low), "c": str(bar.close), "v": bar.volume} for bar in candles]
        self.activity_scans = 0
        self.changed_rescan = changed_rescan
        self.activity = [{"id": "fixture-fee", "activity_type": "FEE", "date": self.now.date().isoformat(),
                          "net_amount": "-0.07"}, cfee(4)]
        self.crypto_positions = [{"symbol": "ETHUSD", "asset_class": "crypto", "qty": "0.2",
                                  "avg_entry_price": "1000", "unrealized_pl": "0", "side": "long"}]

    def request(self, method, url, headers, payload):
        parts = urlsplit(url)
        params = parse_qs(parts.query)
        if parts.path == "/v2/account/activities":
            self.assert_paper_get(method, parts)
            if "page_token" in params:
                return []
            self.activity_scans += 1
            if self.changed_rescan and self.activity_scans == 2:
                return [{**self.activity[0], "net_amount": "-0.08"}, self.activity[1]]
            return self.activity
        if parts.path == "/v2/calendar":
            return [{"date": self.now.date().isoformat(), "open": "09:30", "close": "16:00"}]
        if parts.path == "/v2/positions":
            self.assert_paper_get(method, parts)
            return self.crypto_positions + super().request(method, url, headers, payload)
        if parts.path == "/v2/stocks/bars" and params.get("symbols") == [SYM]:
            return {"bars": {SYM: self.candles}, "next_page_token": None}
        if parts.path == "/v2/stocks/snapshots" and params.get("symbols") == [SYM]:
            return {SYM: {"latestQuote": {"bp": "5.31", "ap": "5.32", "t": self.now.isoformat()}}}
        return super().request(method, url, headers, payload)

    @staticmethod
    def assert_paper_get(method, parts):
        assert method == "GET" and parts.hostname == "paper-api.alpaca.markets"


class HostedStockLedgerTests(unittest.TestCase):
    def run_worker(self, directory, *, changed_rescan=False, horizon_days=2, regulatory_fee=True, providers=PROVIDERS):
        candles = seq(FLAG, symbol=SYM)
        cfg = replace(armed_config(directory), day_trade_profile=PROFILE_ID,
                      accounting_history_start=(candles[-1].end - timedelta(days=horizon_days)).isoformat(),
                      accounting_baseline_auto=True)
        cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
        venue = MondayVenue(cfg, candles, changed_rescan=changed_rescan)
        if not regulatory_fee:
            venue.activity = [record for record in venue.activity if record["activity_type"] != "FEE"]
        clock = lambda: venue.now
        client = StockPaperClient(cfg, transport=venue.request, clock=clock)
        worker = ObservationWorker(cfg, provider=client, snapshot_builder=NoLargeCapSignal(),
                                   stock_execution=True, clock=clock)
        worker.day_trade = DayTradeEquitySession(cfg, client, worker.journal, providers=providers, clock=clock)
        with worker:
            cycle = worker.cycle()
            health = worker.execution_status()
        return worker, venue, cycle, health

    def test_certified_mixed_account_and_real_candle_reach_paper_order(self):
        with tempfile.TemporaryDirectory() as directory:
            worker, venue, cycle, health = self.run_worker(directory)
            self.assertEqual(venue.activity_scans, 2)
            self.assertTrue(cycle["accounting"]["complete"], cycle["blockers"])
            self.assertEqual(cycle["accounting"]["fees"], "0.07")
            self.assertEqual(cycle["accounting"]["completeness_certification"]["segregated_non_equity_count"], 1)
            self.assertTrue(health["stock_strategy"]["ledger"]["ready"])
            orders = [call for call in venue.calls if call["method"] == "POST"]
            self.assertEqual(len(orders), 1, cycle["day_trade"])
            self.assertEqual(urlsplit(orders[0]["url"]).hostname, "paper-api.alpaca.markets")
            order = orders[0]["payload"]
            self.assertEqual((order["symbol"], order["side"], order["type"]), (SYM, "buy", "limit"))
            self.assertFalse(order["extended_hours"])
            self.assertLessEqual(Decimal(order["limit_price"]) * int(order["qty"]), Decimal("1000"))
            self.assertEqual(len(worker.journal.events(event_type=REQUESTED)), 1)
            events = worker.journal.events(CANDLE_JOURNAL_RUN, event_type=CANDLE_JOURNAL_EVENT)
            rows = events[0]["payload"]["decisions"]
            self.assertEqual(len(rows), cycle["day_trade"]["candle_decisions"])
            self.assertTrue(any(row["timeframe"] == "5m" and not row["accepted"] for row in rows))
            self.assertEqual(sum(row["submitted"] for row in rows), 1)

    def test_activity_change_blocks_orders_but_records_candle_reasons(self):
        with tempfile.TemporaryDirectory() as directory:
            worker, venue, cycle, health = self.run_worker(directory, changed_rescan=True)
            self.assertFalse(health["stock_strategy"]["ledger"]["ready"])
            self.assertIn("activity_rescan_mismatch", health["stock_strategy"]["ledger"]["blockers"])
            self.assertIn("session_ledger_incomplete", health["day_trade_session"]["entry_blockers"])
            self.assertFalse(any(call["method"] == "POST" for call in venue.calls))
            batch = worker.journal.latest(CANDLE_JOURNAL_EVENT, CANDLE_JOURNAL_RUN)
            self.assertTrue(any(row["accepted"] and not row["submitted"]
                                and "session_ledger_incomplete" in row["entry_blockers"]
                                for row in batch["payload"]["decisions"]))

    def test_health_reports_sec_float_skip_totals_without_tickers(self):
        provider = SecOutstandingFloatProvider(UA, transport=InMemorySec())
        providers = replace(PROVIDERS, float_provider=provider, gainers_scanner=Scanner([row("WXYZ"), row("QRST")]))
        with tempfile.TemporaryDirectory() as directory:
            _, venue, _, health = self.run_worker(directory, providers=providers)
        status = health["day_trade_session"]["scan"]["float_provider"]
        self.assertEqual(status["skip_reasons"], {"sec_ticker_unresolved": 2})
        self.assertNotIn("WXYZ", str(status))
        self.assertNotIn(UA, str(status))
        self.assertFalse(any(call["method"] == "POST" for call in venue.calls))

    def test_actual_cost_policy_accepts_certified_zero_equity_fees(self):
        with tempfile.TemporaryDirectory() as directory:
            _, venue, cycle, health = self.run_worker(directory, regulatory_fee=False)
            self.assertEqual(venue.activity_scans, 2)
            self.assertTrue(health["stock_strategy"]["ledger"]["ready"])
            self.assertTrue(cycle["accounting"]["complete"])
            self.assertEqual(cycle["accounting"]["cost_basis"], "provider_activity_evidence")
            self.assertEqual(Decimal(cycle["accounting"]["fees"]), 0)

    def test_anchor_after_account_creation_does_not_claim_a_mixed_book_is_flat(self):
        with tempfile.TemporaryDirectory() as directory:
            _, venue, cycle, health = self.run_worker(directory, horizon_days=0.5)
            self.assertIn("opening_inventory_unproven", health["stock_strategy"]["ledger"]["blockers"])
            self.assertFalse(cycle["accounting"]["complete"])
            self.assertFalse(any(call["method"] == "POST" for call in venue.calls))

    def test_matching_but_non_exhaustive_rescan_never_certifies_fees(self):
        provider = Provider([crypto_fill(1)])
        batch = fetch_activities(provider, account_id=ACCOUNT, after=START, until=END)
        partial = replace(batch, coverage={**batch.coverage, "activity_pages_exhausted": False})
        cert = certify_import(provider, batch, account_id=ACCOUNT, after=START, until=END,
                              fetch=lambda *args, **kwargs: partial)
        self.assertIn("rescan_activity_page_end_unverified", cert.reasons)
        self.assertFalse(cert.fees_complete)


class CandleExportTests(unittest.TestCase):
    def test_batch_retry_preserves_stable_row_keys_and_resumes_at_next_offset(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), supabase_url="https://fixture.supabase.co",
                          supabase_service_role_key="sb_secret_FIXTURE", owner_user_id=ACCOUNT)
            journal = Journal(cfg.db_path)
            clock = lambda: seq(FLAG, symbol=SYM)[-1].end
            worker = SimpleNamespace(journal=journal, day_trade=object())
            seen, calls = set(), []

            def transport(method, url, headers, payload):
                self.assertEqual(urlsplit(url).hostname, "fixture.supabase.co")
                self.assertEqual(method, "POST")
                self.assertIn("resolution=ignore-duplicates", headers["Prefer"])
                calls.append(payload)
                seen.update(row["event_key"] for row in payload)
                if len(calls) == 1:
                    raise TimeoutError("synthetic timeout after commit")
                return None

            logger = PaperRunLogger(cfg, transport=transport, clock=clock)
            logger.run_id, logger.run_key = ACCOUNT, "paper-fixture"
            row = {"symbol": SYM, "bar_end": clock().isoformat(), "accepted": False, "reasons": ["no_pattern"]}
            journal.append(CANDLE_JOURNAL_RUN, CANDLE_JOURNAL_EVENT,
                           {"profile": PROFILE_ID, "decisions": [row] * 251}, key="candle-batch:fixture")
            with self.assertRaises(PaperRunLoggingError):
                record_candle_decisions(worker, logger)
            self.assertIsNone(journal.latest("paper_candle_export_checkpoint", CANDLE_JOURNAL_RUN))
            logger = PaperRunLogger(cfg, transport=transport, clock=clock)
            logger.run_id, logger.run_key = "00000000-0000-4000-8000-000000000004", "paper-after-restart"
            record_candle_decisions(worker, logger)
            self.assertEqual([row["event_key"] for row in calls[0]], [row["event_key"] for row in calls[1]])
            record_candle_decisions(worker, logger)
            record_candle_decisions(worker, logger)
            self.assertEqual([len(batch) for batch in calls], [250, 250, 1])
            self.assertEqual(len(seen), 251)
            self.assertTrue(all(row["kind"] == "signal_evaluated" and row["payload"]["mode"] == "paper"
                                for call in calls for row in call))
