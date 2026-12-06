from dataclasses import replace
from datetime import datetime, time
import tempfile
import unittest

from momentum.alpaca import PaperDisabled
from momentum.config import Config, ConfigError
from momentum.day_trade_session import DayTradeScope
from momentum.journal import Journal
from momentum.models import NY
from momentum.risk import RiskConfig
from momentum.session import PaperSession
from momentum.small_cap_candle_patterns_iex_v1 import CandleIexV1Params, PROFILE_ID
from test_alpaca_adapter_coverage import approved
from worker_fakes import FakeVenue, armed_config


class LargeCapEntriesFlagTests(unittest.TestCase):
    def test_pause_preserves_global_approval_and_watchlist_edits_still_require_review(self):
        default = Config.from_env({"WATCHLIST": "AAPL,MSFT,SPY"})
        paused = Config.from_env({"WATCHLIST": "AAPL,MSFT,SPY", "LARGE_CAP_ENTRIES_ENABLED": "false"})
        self.assertTrue(default.large_cap_entries_enabled)
        self.assertFalse(paused.public()["large_cap_entries_enabled"])
        self.assertEqual(default.review_hash(), paused.review_hash())
        with self.assertRaises(ConfigError):
            Config.from_env({"LARGE_CAP_ENTRIES_ENABLED": "maybe"})
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            self.assertEqual(replace(cfg, large_cap_entries_enabled=False).paper_blockers(), [])
            edited = replace(cfg, watchlist=cfg.watchlist[:-1])
            self.assertIn("exact_paper_configuration_not_reviewed", edited.paper_blockers())

    def test_paused_session_skips_buys_but_still_reconciles(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), large_cap_entries_enabled=False)
            venue = FakeVenue(cfg)
            with PaperSession(cfg, venue.client, clock=lambda: venue.now) as session:
                result = session.cycle(snapshots=[venue.snapshot()], session_ledger=venue.ledger(), execute=True)
            self.assertTrue(result["reconciled"])
            self.assertFalse(result["entries_enabled"])
            self.assertEqual(result["entry_pause_reason"], "large_cap_entries_disabled")
            self.assertFalse(any(call["method"] == "POST" for call in venue.calls))

    def test_adapter_blocks_watchlist_buys_but_allows_reviewed_separate_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), large_cap_entries_enabled=False, day_trade_profile=PROFILE_ID)
            cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            venue = FakeVenue(cfg)
            intent, quote = approved(venue)
            journal = Journal(cfg.db_path)
            with self.assertRaisesRegex(PaperDisabled, "Large-cap paper entries are disabled"):
                venue.client.submit(intent, journal, "watchlist", quote=quote, guard=lambda: True)
            self.assertEqual(venue.calls, [])
            scope = DayTradeScope(PROFILE_ID, CandleIexV1Params().config_id, frozenset(cfg.watchlist))
            scoped_intent = {**intent, "symbol": "SCAP", "profile": scope.profile,
                             "config_id": scope.config_id, "risk_config_id": RiskConfig().config_id}
            order = venue.client.submit(scoped_intent, journal, "small-cap", quote={**quote, "symbol": "SCAP"},
                                        guard=lambda: True, scope=scope)
            self.assertEqual(order["symbol"], "SCAP")
            self.assertFalse(order["extended_hours"])

    def test_paused_watchlist_cancels_opening_orders_and_refuses_replacement(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = FakeVenue(cfg)
            journal = Journal(cfg.db_path)
            with PaperSession(cfg, venue.client, journal=journal, clock=lambda: venue.now) as session:
                session.cycle(snapshots=[venue.snapshot()], session_ledger=venue.ledger(), execute=True)
            order, = venue.orders.values()
            paused = replace(cfg, large_cap_entries_enabled=False)
            venue.client.config = paused
            with self.assertRaisesRegex(PaperDisabled, "Large-cap entry replacements are disabled"):
                venue.client.replace(order, journal, "watchlist", limit_price="9.80")
            with PaperSession(paused, venue.client, journal=journal, clock=lambda: venue.now) as session:
                session.cycle(snapshots=[venue.snapshot()], session_ledger=venue.ledger(), execute=True)
            self.assertTrue(any(call["method"] == "DELETE" for call in venue.calls))
            self.assertFalse(any(call["method"] == "PATCH" for call in venue.calls))

    def test_paused_watchlist_still_flattens_owned_stock(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            venue = FakeVenue(cfg)
            with PaperSession(cfg, venue.client, clock=lambda: venue.now) as session:
                session.cycle(snapshots=[venue.snapshot()], session_ledger=venue.ledger(), execute=True)
            client_id, = venue.orders
            venue.fill(client_id, int(venue.orders[client_id]["qty"]), "9.82")
            paused = replace(cfg, large_cap_entries_enabled=False)
            venue.client.config = paused
            venue.now = datetime.combine(venue.now.date(), time(15, 50), NY)
            with PaperSession(paused, venue.client, clock=lambda: venue.now) as session:
                session.cycle(snapshots=[venue.snapshot()], session_ledger=venue.ledger(), execute=True)
            self.assertTrue(any(c["method"] == "POST" and c["payload"]["side"] == "sell" for c in venue.calls))
