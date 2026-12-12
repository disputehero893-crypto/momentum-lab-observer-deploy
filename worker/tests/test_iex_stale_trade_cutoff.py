"""IEX stale-trade cutoff: the paper session uses the 30 s STOCK_MAX_TRADE_AGE_SECONDS default.

IEX prints are sparse, so the old inherited 2 s quote limit rejected roughly a
quarter of in-window large-cap evaluations as ``stale_trade``. Quotes keep
their own 2 s limit. Paper only; no network.
"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import tempfile
import unittest

from momentum.config import DEFAULT_STOCK_MAX_TRADE_AGE_SECONDS, MAX_STOCK_MAX_TRADE_AGE_SECONDS, Config
from momentum.session import PaperSession
from worker_fakes import FakeVenue, armed_config


def _iso(value):
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _aged_trade_snapshot(venue, trade_age_seconds):
    """Advance the decision clock (and the quote) so only the last trade ages."""
    snapshot = venue.snapshot()
    now = datetime.fromisoformat(snapshot["now"].replace("Z", "+00:00"))
    trade_at = datetime.fromisoformat(snapshot["last_trade"]["timestamp"].replace("Z", "+00:00"))
    later = trade_at + timedelta(seconds=trade_age_seconds)
    shift = later - now
    snapshot["now"] = _iso(later)
    snapshot["quote"] = {**snapshot["quote"], "timestamp": _iso(later), "received_at": _iso(later)}
    return snapshot, shift


def _reasons(cfg, trade_age_seconds):
    venue = FakeVenue(cfg)
    snapshot, shift = _aged_trade_snapshot(venue, trade_age_seconds)
    clock_now = venue.now + shift
    with PaperSession(cfg, venue.client, clock=lambda: clock_now) as session:
        result = session.cycle(snapshots=[snapshot], session_ledger=venue.ledger(), execute=False)
    return [tuple(decision["strategy"]["reasons"]) for decision in result["decisions"]]


class IexStaleTradeCutoffTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(DEFAULT_STOCK_MAX_TRADE_AGE_SECONDS, 30.0)
        self.assertEqual(MAX_STOCK_MAX_TRADE_AGE_SECONDS, 60.0)
        self.assertLessEqual(DEFAULT_STOCK_MAX_TRADE_AGE_SECONDS, MAX_STOCK_MAX_TRADE_AGE_SECONDS)

    def test_session_accepts_a_10s_old_iex_trade_by_default(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            self.assertEqual(cfg.stock_max_trade_age_seconds, 30.0)
            reasons = _reasons(cfg, 10)
            self.assertTrue(reasons)
            self.assertNotIn(("stale_trade",), reasons)

    def test_session_still_rejects_past_the_default(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            self.assertIn(("stale_trade",), _reasons(cfg, 31))

    def test_env_override_still_tightens_the_session(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), stock_max_trade_age_seconds=2.0)
            self.assertIn(("stale_trade",), _reasons(cfg, 10))

    def test_env_override_parses_and_validates(self):
        self.assertEqual(Config.from_env({"STOCK_MAX_TRADE_AGE_SECONDS": "2"}).stock_max_trade_age_seconds, 2.0)
        self.assertEqual(Config.from_env({"STOCK_MAX_TRADE_AGE_SECONDS": "60"}).stock_max_trade_age_seconds, 60.0)
        self.assertEqual(Config.from_env({}).stock_max_trade_age_seconds, 30.0)

    def test_quote_freshness_is_unchanged(self):
        self.assertEqual(Config.from_env({}).quote_max_age_seconds, Config().quote_max_age_seconds)


if __name__ == "__main__":
    unittest.main()
