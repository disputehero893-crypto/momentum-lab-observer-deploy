"""Session ledger refresh before a day-trade entry. Offline only.

Regression for the Dec 14 2026 ANT higher_low_breakout: accepted and approved by the
paper screen, then refused at the submit guard with
complete_current_session_pnl_and_fee_ledger_missing (session_ledger_stale_before_submit).
The cycle's ledger watermark is set at the activity-accounting stage, before the
large-cap session and the movers scan run; the guard requires it to be at most 15 s old.
A missing, failed or invalid refresh must still refuse the entry.
"""
from datetime import timedelta
import tempfile
import unittest

from momentum.alpaca import PaperClient
from momentum.day_trade_session import DayTradeEquitySession, LEDGER_SUBMIT_HEADROOM_SECONDS
from momentum.journal import Journal
from momentum.ledger import PAPER_SESSION_LEDGER_MAX_AGE_SECONDS
from momentum.risk import RiskConfig

import test_day_trade_session as base

STALE_ERROR = "complete_current_session_pnl_and_fee_ledger_missing"


class LedgerRefreshBeforeSubmitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = base.config(self.tmp.name)
        self.broker = base.Broker()
        self.client = PaperClient(self.cfg, transport=self.broker.request, clock=lambda: self.broker.now)
        self.journal = Journal(self.cfg.db_path, sample_seconds=0, min_free_bytes=0)
        self.refresh_calls = 0

    def tearDown(self):
        self.tmp.cleanup()

    def session(self):
        engine = base.PatternEngine(RiskConfig(), base.PROVIDERS, data_feed="iex")
        s = DayTradeEquitySession(self.cfg, self.client, self.journal, providers=base.PROVIDERS, engine=engine,
                                  clock=lambda: self.broker.now)
        screen = s._screen

        def slow_screen(*args):
            # Positions read + journal scan take time in production.
            result = screen(*args)
            self.broker.now += timedelta(seconds=1)
            return result

        s._screen = slow_screen
        return s

    def ledger(self, age_seconds):
        return {**base.LEDGER, "as_of": (self.broker.now - timedelta(seconds=age_seconds)).isoformat()}

    def fresh(self):
        self.refresh_calls += 1
        return self.ledger(0)

    def test_constants_leave_headroom_inside_the_ledger_max_age(self):
        self.assertEqual(PAPER_SESSION_LEDGER_MAX_AGE_SECONDS, 15)
        self.assertTrue(0 < LEDGER_SUBMIT_HEADROOM_SECONDS < PAPER_SESSION_LEDGER_MAX_AGE_SECONDS)

    def test_ant_like_aging_ledger_without_refresh_is_still_refused(self):
        out = self.session().cycle(execute=True, session_ledger=self.ledger(14.5))
        self.assertEqual(out["actions"][0]["error"], STALE_ERROR, out)
        self.assertEqual(out["actions"][0]["error_code"], "session_ledger_stale_before_submit")
        self.assertEqual(self.broker.posts, [])

    def test_ant_like_aging_ledger_is_refreshed_and_the_entry_is_submitted(self):
        out = self.session().cycle(execute=True, session_ledger=self.ledger(14.5), refresh_ledger=self.fresh)
        action = out["actions"][0]
        self.assertTrue(action["submitted"], out)
        self.assertEqual(action["paper_intent_reason"], "approved_for_paper_only")
        self.assertEqual(self.refresh_calls, 1)
        self.assertEqual(out["ledger_refreshes"], 1)
        self.assertEqual(len(self.broker.posts), 1)

    def test_missing_ledger_at_cycle_start_is_refreshed_for_an_armed_entry(self):
        out = self.session().cycle(execute=True, session_ledger=None, refresh_ledger=self.fresh)
        self.assertTrue(out["actions"][0]["submitted"], out)
        self.assertEqual(len(self.broker.posts), 1)

    def test_fresh_ledger_is_not_refreshed(self):
        out = self.session().cycle(execute=True, session_ledger=self.ledger(1), refresh_ledger=self.fresh)
        self.assertTrue(out["actions"][0]["submitted"], out)
        self.assertEqual(self.refresh_calls, 0)
        self.assertNotIn("ledger_refreshes", out)

    def test_unarmed_cycle_never_refreshes_or_submits(self):
        out = self.session().cycle(execute=False, session_ledger=self.ledger(14.5), refresh_ledger=self.fresh)
        self.assertEqual(self.refresh_calls, 0)
        self.assertEqual(self.broker.posts, [])
        self.assertEqual(out["actions"][0]["skipped"], "entries_not_armed_or_not_reconciled")

    def test_failed_or_invalid_refresh_still_refuses_the_entry(self):
        def boom():
            raise RuntimeError("FAKE activity import failure")
        refreshes = (
            boom,
            lambda: None,
            lambda: {**self.ledger(0), "complete": False},
            lambda: self.ledger(PAPER_SESSION_LEDGER_MAX_AGE_SECONDS + 1),
            lambda: {**self.ledger(0), "session_date": "2026-11-23"},
        )
        for refresh in refreshes:
            with self.subTest(refresh=refresh):
                self.broker.posts.clear()
                out = self.session().cycle(execute=True, session_ledger=self.ledger(14.5), refresh_ledger=refresh)
                action = out["actions"][0]
                self.assertFalse(action["submitted"], out)
                self.assertTrue(out["ledger_refresh_failed"])
                self.assertEqual(self.broker.posts, [])


if __name__ == "__main__":
    unittest.main()
