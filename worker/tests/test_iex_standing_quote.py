"""IEX standing-quote freshness on the day-trade (movers) entry path. Offline only.

Regression for the Dec 15 2026 ORCL higher_low_breakout: accepted, then refused by
the paper screen as stale_or_invalid_feed because the free IEX quote's source
timestamp (time of the last top-of-book change) was more than 2 s old even though
the snapshot had just been read. A genuinely stale or invalid quote must still fail.
"""
from datetime import timedelta
from decimal import Decimal
import tempfile
import unittest

from momentum.alpaca import PaperClient, PaperDisabled, quote_feed_age, standing_quote_tolerance
from momentum.day_trade_session import DayTradeEquitySession
from momentum.journal import Journal
from momentum.risk import RiskConfig

import test_day_trade_session as base


class SparseIexBroker(base.Broker):
    """Same paper fake, but the IEX quote last changed quote_age seconds ago."""

    def __init__(self, quote_age=6.0):
        super().__init__()
        self.quote_age = quote_age

    def request(self, method, url, headers, payload):
        if "/v2/stocks/snapshots" in url:
            from urllib.parse import urlsplit, parse_qs
            symbols = parse_qs(urlsplit(url).query)["symbols"][0].split(",")
            t = (self.now - timedelta(seconds=self.quote_age)).isoformat()
            return {s: {"latestQuote": {"bp": self.bid, "ap": self.ask, "t": t}} for s in symbols}
        return super().request(method, url, headers, payload)


class StandingIexQuoteEntryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # Production keeps STOCK_MAX_TRADE_AGE_SECONDS=15 and the 2 s quote limit.
        self.cfg = base.config(self.tmp.name, stock_max_trade_age_seconds=15.0)
        self.assertEqual(self.cfg.quote_max_age_seconds, 2.0)
        self.journal = Journal(self.cfg.db_path, sample_seconds=0, min_free_bytes=0)

    def tearDown(self):
        self.tmp.cleanup()

    def run_cycle(self, broker):
        client = PaperClient(self.cfg, transport=broker.request, clock=lambda: broker.now)
        engine = base.PatternEngine(RiskConfig(), base.PROVIDERS, data_feed="iex")
        session = DayTradeEquitySession(self.cfg, client, self.journal, providers=base.PROVIDERS, engine=engine,
                                        clock=lambda: broker.now)
        return session.cycle(execute=True, session_ledger=base.LEDGER)

    def test_orcl_like_quiet_iex_quote_read_just_now_is_submitted(self):
        broker = SparseIexBroker(quote_age=6.0)
        out = self.run_cycle(broker)
        action = out["actions"][0]
        self.assertEqual(action["paper_intent_reason"], "approved_for_paper_only", out)
        self.assertTrue(action["submitted"], out)
        self.assertEqual(len(broker.posts), 1)
        self.assertEqual((broker.posts[0]["side"], broker.posts[0]["type"]), ("buy", "limit"))

    def test_quote_older_than_reviewed_iex_tolerance_still_fails_the_screen(self):
        broker = SparseIexBroker(quote_age=16.0)
        out = self.run_cycle(broker)
        self.assertEqual(out["actions"][0]["paper_intent_reason"], "stale_or_invalid_feed", out)
        self.assertEqual(broker.posts, [])

    def test_one_sided_or_crossed_quiet_quote_still_fails_the_screen(self):
        for bid, ask in (("0", "10.10"), ("10.12", "10.10")):
            with self.subTest(bid=bid, ask=ask):
                broker = SparseIexBroker(quote_age=6.0)
                broker.bid, broker.ask = bid, ask
                out = self.run_cycle(broker)
                self.assertEqual(out["actions"][0]["paper_intent_reason"], "stale_or_invalid_feed", out)
                self.assertEqual(broker.posts, [])

    def test_future_dated_quote_still_fails_the_screen(self):
        broker = SparseIexBroker(quote_age=-5.0)
        out = self.run_cycle(broker)
        self.assertEqual(out["actions"][0]["paper_intent_reason"], "stale_or_invalid_feed", out)
        self.assertEqual(broker.posts, [])


class QuoteFeedAgeTests(unittest.TestCase):
    def setUp(self):
        self.now = base.NOW

    def quote(self, source_age, receipt_age=0.5, bid="10.09", ask="10.10", feed="iex"):
        return {"symbol": "ORCL", "bid": bid, "ask": ask, "feed": feed,
                "timestamp": (self.now - timedelta(seconds=source_age)).isoformat(),
                "received_at": (self.now - timedelta(seconds=receipt_age)).isoformat()}

    def test_strict_rule_without_tolerance(self):
        self.assertEqual(quote_feed_age(self.quote(6), self.now), 6.0)
        self.assertEqual(quote_feed_age(self.quote(1, receipt_age=3), self.now), 3.0)

    def test_standing_iex_quote_uses_receipt_age(self):
        self.assertEqual(quote_feed_age(self.quote(6), self.now, standing_tolerance=15.0), 0.5)
        # A slow read is still too old for the 2 s limit even when the book is standing.
        self.assertEqual(quote_feed_age(self.quote(6, receipt_age=3), self.now, standing_tolerance=15.0), 3.0)

    def test_non_iex_old_invalid_and_future_quotes_keep_strict_rule(self):
        self.assertEqual(quote_feed_age(self.quote(6, feed="sip"), self.now, standing_tolerance=15.0), 6.0)
        self.assertEqual(quote_feed_age(self.quote(16), self.now, standing_tolerance=15.0), 16.0)
        self.assertEqual(quote_feed_age(self.quote(6, bid="0"), self.now, standing_tolerance=15.0), 6.0)
        self.assertEqual(quote_feed_age(self.quote(6, bid="x"), self.now, standing_tolerance=15.0), 6.0)
        self.assertEqual(quote_feed_age(self.quote(6, bid="10.11"), self.now, standing_tolerance=15.0), 6.0)
        self.assertEqual(quote_feed_age(self.quote(-1), self.now, standing_tolerance=15.0), -1.0)
        self.assertEqual(quote_feed_age(self.quote(1, receipt_age=-1), self.now, standing_tolerance=15.0), -1.0)

    def test_tolerance_comes_only_from_the_reviewed_iex_trade_age(self):
        class Cfg:
            data_feed, stock_max_trade_age_seconds = "iex", 15.0
        self.assertEqual(standing_quote_tolerance(Cfg()), 15.0)
        Cfg.data_feed = "sip"
        self.assertIsNone(standing_quote_tolerance(Cfg()))
        Cfg.data_feed, Cfg.stock_max_trade_age_seconds = "iex", 0
        self.assertIsNone(standing_quote_tolerance(Cfg()))
        Cfg.stock_max_trade_age_seconds = "15"
        self.assertIsNone(standing_quote_tolerance(Cfg()))
        self.assertIsNone(standing_quote_tolerance(object()))


class SubmissionRecheckTests(unittest.TestCase):
    def test_large_cap_submit_recheck_stays_strict_and_day_trade_accepts_standing_quote(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = base.config(tmp, stock_max_trade_age_seconds=15.0)
            broker = base.Broker()
            client = PaperClient(cfg, transport=broker.request, clock=lambda: broker.now)
            now = broker.now
            quote = {"symbol": "ORCL", "bid": "10.09", "ask": "10.10", "feed": "iex",
                     "timestamp": (now - timedelta(seconds=6)).isoformat(), "received_at": now.isoformat()}
            intent = {"side": "sell", "observed_at": now.isoformat()}
            with self.assertRaisesRegex(PaperDisabled, "Quote stale before order submission"):
                client._submission_freshness(intent, quote)
            client._submission_freshness(intent, quote, day_trade=True)
            stale = {**quote, "timestamp": (now - timedelta(seconds=16)).isoformat()}
            with self.assertRaisesRegex(PaperDisabled, "Quote stale before order submission"):
                client._submission_freshness(intent, stale, day_trade=True)


if __name__ == "__main__":
    unittest.main()
