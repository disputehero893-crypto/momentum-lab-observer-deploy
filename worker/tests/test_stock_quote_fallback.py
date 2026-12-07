"""PAPER-ONLY, OBSERVE-ONLY stock IEX quote fallback (STOCK_QUOTE_FALLBACK_MODE).

When the IEX quote is zero, missing or stale, observe mode re-evaluates the
unchanged stock strategy on a synthetic quote built from the IEX last trade and
a 1-minute-bar spread proxy, and logs a tagged observation. It never reaches
risk, sizing or order submission."""
from copy import deepcopy
from dataclasses import replace
from datetime import timedelta
import tempfile
import unittest

from momentum import stock_quote_fallback
from momentum.config import Config, ConfigError
from momentum.session import PaperSession
from momentum.strategy import evaluate_setup
from test_strategy import experimental, valid_snapshot
from worker_fakes import FakeVenue, armed_config

ENV = {"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true", "ALPACA_API_KEY": "k", "ALPACA_SECRET_KEY": "s"}


class _Cfg:
    def __init__(self, mode):
        self.stock_quote_fallback_mode = mode


def zero_quote(snapshot):
    snapshot = deepcopy(snapshot)
    snapshot["quote"].update(bid="0", ask="0")
    return snapshot


def stale_quote(snapshot, seconds=120):
    from datetime import datetime
    snapshot = deepcopy(snapshot)
    stamp = datetime.fromisoformat(snapshot["now"]) - timedelta(seconds=seconds)
    snapshot["quote"]["timestamp"] = stamp.isoformat()
    return snapshot


class ConfigTests(unittest.TestCase):
    def test_default_off_keeps_reviewed_hash(self):
        base = Config.from_env(ENV)
        self.assertEqual(base.stock_quote_fallback_mode, "off")
        self.assertEqual(base.review_hash(), Config.from_env({**ENV, "STOCK_QUOTE_FALLBACK_MODE": "off"}).review_hash())

    def test_observe_changes_hash_and_is_paper_only(self):
        observe = Config.from_env({**ENV, "STOCK_QUOTE_FALLBACK_MODE": "observe"})
        self.assertEqual(observe.stock_quote_fallback_mode, "observe")
        self.assertNotEqual(observe.review_hash(), Config.from_env(ENV).review_hash())
        self.assertEqual(observe.public()["stock_quote_fallback_mode"], "observe")
        for bad in ("on", "trade", "execute", "live"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Config.from_env({**ENV, "STOCK_QUOTE_FALLBACK_MODE": bad})
        with self.assertRaises(ConfigError):
            Config.from_env({**ENV, "MOMENTUM_MODE": "demo", "STOCK_QUOTE_FALLBACK_MODE": "observe"})


class ObserveTests(unittest.TestCase):
    def test_off_mode_returns_nothing(self):
        self.assertIsNone(stock_quote_fallback.observe(_Cfg("off"), zero_quote(valid_snapshot()), experimental()))

    def test_usable_quote_is_not_duplicated(self):
        self.assertIsNone(stock_quote_fallback.observe(_Cfg("observe"), valid_snapshot(), experimental()))

    def test_zero_quote_is_evaluated_with_last_trade_and_bar_proxy(self):
        snap = zero_quote(valid_snapshot())
        self.assertEqual(evaluate_setup(snap, experimental()).reasons, ("number_must_be_positive",))
        out = stock_quote_fallback.observe(_Cfg("observe"), snap, experimental())
        self.assertEqual(out["trigger"], "quote_zero")
        self.assertEqual(out["proxy_source"], "1m_bar_high_low_median")
        self.assertEqual(out["last_trade_price"], snap["last_trade"]["price"])
        self.assertTrue(out["reasons"])
        self.assertNotIn("number_must_be_positive", out["reasons"])

    def test_stale_quote_is_detected(self):
        out = stock_quote_fallback.observe(_Cfg("observe"), stale_quote(valid_snapshot()), experimental())
        self.assertEqual(out["trigger"], "quote_stale")

    def test_record_never_carries_an_order(self):
        for snap in (zero_quote(valid_snapshot()), stale_quote(valid_snapshot())):
            out = stock_quote_fallback.observe(_Cfg("observe"), snap, experimental())
            self.assertIs(out["accepted"], False)
            self.assertIs(out["observe_only"], True)
            self.assertEqual(out["order_path"], "none")
            for key in ("intent", "order", "qty", "entry_limit", "limit_price"):
                self.assertNotIn(key, out)

    def test_missing_last_trade_is_reported_not_raised(self):
        snap = zero_quote(valid_snapshot())
        snap["last_trade"] = {}
        out = stock_quote_fallback.observe(_Cfg("observe"), snap, experimental())
        self.assertEqual(out["reasons"], ["missing_or_invalid_number"])
        self.assertIs(out["accepted"], False)


class SessionTests(unittest.TestCase):
    def run_cycle(self, mode, snapshot_fn):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), stock_quote_fallback_mode=mode)
            cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            venue = FakeVenue(cfg)
            with PaperSession(cfg, venue.client, clock=lambda: venue.now) as session:
                result = session.cycle(snapshots=[snapshot_fn(venue.snapshot())], session_ledger=venue.ledger(),
                                       execute=True)
            posts = [c for c in venue.calls if c["method"] == "POST"]
            return result, posts

    def test_fallback_setup_is_logged_but_no_order_is_submitted(self):
        result, posts = self.run_cycle("observe", zero_quote)
        decision = result["decisions"][0]
        self.assertIn("quote_fallback_observation", decision)
        self.assertIs(decision["quote_fallback_observation"]["accepted"], False)
        self.assertFalse(decision["strategy"]["accepted"])
        self.assertEqual(posts, [])
        self.assertFalse(any(a.get("submitted") for a in result["actions"]))

    def test_off_mode_adds_no_observation(self):
        result, posts = self.run_cycle("off", zero_quote)
        self.assertNotIn("quote_fallback_observation", result["decisions"][0])
        self.assertEqual(posts, [])

    def test_fresh_quote_behaviour_unchanged_between_modes(self):
        off, off_posts = self.run_cycle("off", lambda s: s)
        observe, observe_posts = self.run_cycle("observe", lambda s: s)
        self.assertEqual([d["strategy"] for d in off["decisions"]], [d["strategy"] for d in observe["decisions"]])
        self.assertNotIn("quote_fallback_observation", observe["decisions"][0])
        self.assertEqual(len(off_posts), len(observe_posts))


if __name__ == "__main__":
    unittest.main()
