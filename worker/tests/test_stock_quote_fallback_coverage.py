"""Offline edge cases for the OBSERVE-ONLY movers quote fallback (momentum.stock_quote_fallback).

Paper only, observation only: pure functions over in-memory dicts. No client,
no sockets, no keys, no orders. Every record must stay accepted=False.
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest

from momentum import stock_quote_fallback as sqf

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
OBSERVE = SimpleNamespace(stock_quote_fallback_mode="observe")


def bars(high="10.10", low="10.00", count=5):
    return [{"high": high, "low": low} for _ in range(count)]


def trade(price="10.05", age=1.0):
    return {"latestTrade": {"p": price, "t": (NOW - timedelta(seconds=age)).isoformat()}}


class MoversEntryEdgeTests(unittest.TestCase):
    def observe(self, **kw):
        args = dict(symbol="FAKE", quote=None, raw_snapshot=trade(), bars=bars(), now=NOW,
                    max_quote_age_seconds=5)
        args.update(kw)
        return sqf.observe_movers_entry(OBSERVE, **args)

    def test_quote_problem_raising_is_treated_as_stale(self):
        # now without isoformat() makes the freshness probe itself raise.
        record = self.observe(quote={"bid": "10", "ask": "10.1"}, now=object())
        self.assertEqual(record["trigger"], "quote_stale")
        # The age computation cannot run either, so the trade is not fresh.
        self.assertIsNone(record["last_trade_age_seconds"])
        self.assertIn("stale_or_invalid_feed", record["reasons"])
        self.assertFalse(record["accepted"])
        self.assertFalse(record["would_accept"])

    def test_unparseable_last_trade_price_is_missing(self):
        for price in ("not-a-number", None, True):
            with self.subTest(price=price):
                record = self.observe(raw_snapshot={"latestTrade": {"p": price, "t": NOW.isoformat()}})
                self.assertEqual(record["reasons"], ["fallback_last_trade_missing"])
                self.assertFalse(record["accepted"])

    def test_wide_proxy_makes_synthetic_bid_non_positive(self):
        record = self.observe(raw_snapshot=trade(price="0.10"), bars=bars(high="1.50", low="0.50"))
        self.assertIn("number_must_be_positive", record["reasons"])
        self.assertFalse(record["would_accept"])
        self.assertTrue(record["synthetic_bid"].startswith("-"))

    def test_unparseable_trade_timestamp_is_stale(self):
        record = self.observe(raw_snapshot={"latestTrade": {"p": "10.05", "t": "yesterday"}})
        self.assertIsNone(record["last_trade_age_seconds"])
        self.assertEqual(record["reasons"], ["stale_or_invalid_feed"])

    def test_bad_entry_limit_only_omits_the_comparison(self):
        record = self.observe(entry_limit="not-a-price")
        self.assertNotIn("synthetic_ask_above_entry_limit", record)
        self.assertEqual(record["reasons"], [])
        self.assertTrue(record["would_accept"])
        self.assertFalse(record["accepted"])
        record = self.observe(entry_limit="10.00")
        self.assertTrue(record["synthetic_ask_above_entry_limit"])

    def test_unexpected_error_returns_none_never_raises(self):
        class Exploding:
            @property
            def stock_quote_fallback_mode(self):
                raise RuntimeError("config read failed")
        self.assertIsNone(sqf.observe_movers_entry(
            Exploding(), symbol="FAKE", quote=None, raw_snapshot=trade(), bars=bars(), now=NOW,
            max_quote_age_seconds=5))

        class BadSymbol:
            def __str__(self):
                raise RuntimeError("symbol render failed")
        self.assertIsNone(self.observe(symbol=BadSymbol()))

    def test_record_never_carries_order_fields(self):
        record = self.observe(entry_limit="10.20")
        for forbidden in ("qty", "quantity", "intent", "order", "limit_price", "client_order_id"):
            self.assertNotIn(forbidden, record)
        self.assertEqual(record["order_path"], "none")


if __name__ == "__main__":
    unittest.main()
