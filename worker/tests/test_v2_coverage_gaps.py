"""Coverage gaps in the live V2 helpers (tests only, paper only, offline).

Fills the defensive branches that the feature suites for Execution & Safety
Foundation V2 (execution_safety), the observe-only IEX quote fallback
(stock_quote_fallback) and Stocks Liquid Momentum V2 (stock_momentum_v2) left
unexercised. No runtime code changes, no network, no orders.
"""
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal as D
import tempfile
import unittest

from momentum import stock_quote_fallback as qf
from momentum.execution_safety import (ExcursionTracker, crypto_daily_loss_cutoff_hit, stock_daily_loss_cutoff_hit,
                                       stock_session_net_pnl)
from momentum.models import InputError, Quote
from momentum.stock_momentum_v2 import (_ny_day, _parse_bars, atr, ema, entry_limit_reason, evaluate_momentum_setup,
                                        five_minute_bars, session_vwap)
from momentum.strategy import load_strategy
from test_stock_momentum_v2 import MOMENTUM, NOW, at_now, momentum_config, venue_snapshot
from test_strategy import experimental, valid_snapshot
from worker_fakes import FakeVenue


class _Cfg:
    def __init__(self, **values):
        self.__dict__.update(values)


class DailyLossCutoffEdgeTests(unittest.TestCase):
    def test_unparseable_or_non_positive_cutoff_disarms(self):
        for raw in ("abc", "nan", "-5", "0", None, object()):
            with self.subTest(raw=raw):
                cfg = _Cfg(crypto_daily_loss_cutoff_usd=raw, stock_daily_loss_cutoff_usd=raw)
                self.assertFalse(crypto_daily_loss_cutoff_hit(cfg, "-1000"))
                self.assertFalse(stock_daily_loss_cutoff_hit(cfg, {"realized_pnl": "-1000", "fees": "0"}))

    def test_missing_attribute_disarms(self):
        self.assertFalse(crypto_daily_loss_cutoff_hit(_Cfg(), "-1000"))
        self.assertFalse(stock_daily_loss_cutoff_hit(_Cfg(), {"realized_pnl": "-1000"}))

    def test_unreadable_crypto_pnl_fails_closed_when_armed(self):
        cfg = _Cfg(crypto_daily_loss_cutoff_usd="30")
        for bad in ("not-a-number", None, "", object()):
            with self.subTest(bad=bad):
                self.assertTrue(crypto_daily_loss_cutoff_hit(cfg, bad))
        self.assertTrue(crypto_daily_loss_cutoff_hit(cfg, "-30"))
        self.assertFalse(crypto_daily_loss_cutoff_hit(cfg, "-29.99"))

    def test_stock_net_pnl_unreadable_ledger_is_none_and_not_a_hit(self):
        for ledger in (None, [], {}, {"fees": "1"}, {"realized_pnl": "x"}, {"realized_pnl": "1", "fees": "y"}):
            with self.subTest(ledger=ledger):
                self.assertIsNone(stock_session_net_pnl(ledger))
                self.assertFalse(stock_daily_loss_cutoff_hit(_Cfg(stock_daily_loss_cutoff_usd="24"), ledger))
        self.assertEqual(stock_session_net_pnl({"realized_pnl": "-20", "fees": "4"}), D("-24"))
        self.assertEqual(stock_session_net_pnl({"realized_pnl": "-20", "fees": None}), D("-20"))
        self.assertTrue(stock_daily_loss_cutoff_hit(_Cfg(stock_daily_loss_cutoff_usd="24"),
                                                    {"realized_pnl": "-20", "fees": "4"}))


class ExcursionTrackerEdgeTests(unittest.TestCase):
    def test_summary_with_bad_inputs_or_untracked_pair_is_empty(self):
        tracker = ExcursionTracker()
        tracker.start("BTC/USD", "100", "t0")
        self.assertEqual(tracker.summary("BTC/USD", "bad", "1"), {})
        self.assertEqual(tracker.summary("BTC/USD", "100", "bad"), {})
        self.assertEqual(tracker.summary("BTC/USD", "0", "1"), {})
        self.assertEqual(tracker.summary("ETH/USD", "100", "1"), {})

    def test_observe_before_start_and_clear(self):
        tracker = ExcursionTracker()
        tracker.observe("ETH/USD", "50", "t1")
        tracker.observe("ETH/USD", "52.5", "t2")
        tracker.observe("ETH/USD", "49", "t3")
        self.assertEqual(tracker.get("ETH/USD"), {"high": D("52.5"), "low": D("49"), "since": "t1"})
        out = tracker.summary("ETH/USD", "50", "2", exit_price="53")
        self.assertEqual((out["mfe_bid"], out["mae_bid"], out["mfe_usd"], out["mae_usd"]), ("53", "49", "6", "-2"))
        self.assertEqual(out["mfe_pct"], "6")
        tracker.clear("ETH/USD")
        tracker.clear("ETH/USD")  # idempotent
        self.assertIsNone(tracker.get("ETH/USD"))


class QuoteFallbackEdgeTests(unittest.TestCase):
    OBSERVE = _Cfg(stock_quote_fallback_mode="observe")

    def zero(self):
        snap = valid_snapshot()
        snap["quote"].update(bid="0", ask="0")
        return snap

    def test_unknown_or_missing_mode_is_off(self):
        self.assertEqual(qf.fallback_mode(_Cfg()), "off")
        self.assertEqual(qf.fallback_mode(_Cfg(stock_quote_fallback_mode="trade")), "off")
        self.assertIsNone(qf.observe(_Cfg(stock_quote_fallback_mode="live"), self.zero(), experimental()))
        self.assertIsNone(qf.observe(self.OBSERVE, ["not", "a", "dict"], experimental()))

    def test_quote_problem_classifies_each_bad_quote(self):
        snap = valid_snapshot()
        cases = {
            "quote_missing": [lambda s: s.pop("quote"), lambda s: s.update(quote={}), lambda s: s.update(quote="x")],
            "quote_zero": [lambda s: s["quote"].update(bid="abc"), lambda s: s["quote"].update(ask=None),
                           lambda s: s["quote"].update(bid="-1")],
            "quote_stale": [lambda s: s["quote"].update(timestamp="not-a-time"), lambda s: s.update(now=None)],
        }
        for expected, mutations in cases.items():
            for mutate in mutations:
                s = valid_snapshot()
                mutate(s)
                with self.subTest(expected=expected):
                    self.assertEqual(qf.quote_problem(s, 2), expected)
        self.assertIsNone(qf.quote_problem(snap, 2))

    def test_strategy_without_quote_age_is_treated_as_stale(self):
        out = qf.observe(self.OBSERVE, valid_snapshot(), object())
        self.assertEqual(out["trigger"], "quote_stale")
        self.assertIs(out["accepted"], False)
        self.assertEqual(out["order_path"], "none")

    def test_bad_last_trade_and_bars_are_reported_not_raised(self):
        cases = {
            "fallback_last_trade_missing": [lambda s: s.update(last_trade="x"), lambda s: s.pop("last_trade"),
                                            lambda s: s["last_trade"].update(price="0")],
            "fallback_bars_missing": [lambda s: s.update(bars="x"), lambda s: s.update(bars=[]),
                                      lambda s: s.update(bars=[{"high": "1", "low": "2"}])],
        }
        for expected, mutations in cases.items():
            for mutate in mutations:
                s = self.zero()
                mutate(s)
                with self.subTest(expected=expected):
                    out = qf.observe(self.OBSERVE, s, experimental())
                    self.assertEqual(out["reasons"], [expected])
                    self.assertIs(out["accepted"], False)
                    self.assertIs(out["would_accept"], False)
                    self.assertNotIn("spread_proxy", out)

    def test_spread_proxy_floor_is_one_cent(self):
        s = self.zero()
        for bar in s["bars"]:
            bar["high"] = bar["low"]
        out = qf.observe(self.OBSERVE, s, experimental())
        self.assertEqual(D(out["spread_proxy"]), D("0.01"))
        self.assertIs(out["accepted"], False)


class MomentumBarHelperTests(unittest.TestCase):
    def test_out_of_order_minutes_keep_first_open_and_last_close(self):
        m = lambda t, o, h, l, c, v: {"t": t, "o": o, "h": h, "l": l, "c": c, "v": v}
        rows = [m("2026-10-16T13:32:00Z", 11, 11.5, 10.9, 11.4, 30),
                m("2026-10-16T13:30:00Z", 10, 10.5, 9.8, 10.2, 10),
                m("2026-10-16T13:34:00Z", 11.4, 12, 11.3, 11.9, 20),
                m("2026-10-16T13:31:00Z", 10.2, 11, 10.1, 10.9, 40)]
        (bar,) = five_minute_bars(rows, datetime(2026, 10, 16, 13, 35, tzinfo=timezone.utc))
        self.assertEqual((bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"]),
                         ("10", "12", "9.8", "11.9", "100"))

    def test_limit_keeps_newest_buckets(self):
        rows = [{"t": (datetime(2026, 10, 16, 13, 30, tzinfo=timezone.utc) + timedelta(minutes=5 * i)).isoformat(),
                 "o": 1, "h": 1, "l": 1, "c": 1, "v": i} for i in range(6)]
        out = five_minute_bars(rows, datetime(2026, 10, 16, 16, tzinfo=timezone.utc), limit=2)
        self.assertEqual([r["volume"] for r in out], ["4", "5"])

    def test_session_vwap_skips_open_minute_and_returns_none_without_volume(self):
        rows = [{"t": "2026-10-16T13:30:00Z", "o": 10, "h": 10, "l": 10, "c": 10, "v": 100},
                {"t": "2026-10-16T13:31:00Z", "o": 50, "h": 50, "l": 50, "c": 50, "v": 100}]
        self.assertEqual(D(session_vwap(rows, date(2026, 10, 16), datetime(2026, 10, 16, 13, 31, 30, tzinfo=timezone.utc))),
                         D(10))
        self.assertIsNone(session_vwap(rows, date(2026, 10, 16), datetime(2026, 10, 16, 13, 30, 30, tzinfo=timezone.utc)))
        self.assertIsNone(session_vwap([], date(2026, 10, 16), datetime(2026, 10, 16, 16, tzinfo=timezone.utc)))

    def test_ema_and_atr_need_enough_history(self):
        self.assertIsNone(ema([D(1)] * 19, 20))
        self.assertEqual(ema([D(2)] * 20, 20), D(2))
        bar = {"high": D(2), "low": D(1), "close": D("1.5")}
        self.assertIsNone(atr([bar] * 14, 14))
        self.assertEqual(atr([bar] * 15, 14), D(1))

    def test_parse_bars_rejects_malformed_input(self):
        good = {"start": "2026-10-16T14:25:00+00:00", "open": "10", "high": "11", "low": "9", "close": "10.5",
                "volume": "5"}
        bad_inputs = ["x", None, [1], [dict(good, volume="-1")], [dict(good, high="10.2")],
                      [dict(good, low="10.6")], [good, good],
                      [good, dict(good, start="2026-10-16T14:20:00+00:00")]]
        for rows in bad_inputs:
            with self.subTest(rows=rows), self.assertRaises(InputError):
                _parse_bars(rows)
        self.assertEqual(len(_parse_bars([good, dict(good, start="2026-10-16T14:30:00+00:00")])), 2)

    def test_entry_caps_ignore_unparseable_observed_at(self):
        cfg = load_strategy(MOMENTUM)
        reqs = [{"intent": {"side": "buy", "symbol": "AAPL", "observed_at": "garbage"}},
                {"intent": {"side": "sell", "symbol": "AAPL", "observed_at": NOW}}, {"intent": None}]
        self.assertIsNone(entry_limit_reason(cfg, "AAPL", "2026-10-16", reqs))
        self.assertIsNone(_ny_day(None))
        self.assertEqual(_ny_day(NOW), "2026-10-16")


class _Override:
    """Attribute view of a loaded strategy with a few fields replaced, bypassing config validation
    so the setup's own last-line guards can be reached."""

    def __init__(self, base, **changes):
        self._base, self._changes = base, changes

    def __getattr__(self, name):
        return self._changes[name] if name in self._changes else getattr(self._base, name)


class MomentumSetupGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = momentum_config(self.tmp.name)
        self.strategy = load_strategy(self.cfg.strategy_overrides)
        self.venue = at_now(FakeVenue(self.cfg))
        self.now = datetime.fromisoformat(NOW)

    def run_setup(self, snap, strategy=None, quote=None):
        q = quote or Quote.from_dict(snap["quote"], "iex")
        return evaluate_momentum_setup(snap, strategy or self.strategy, self.now, "AAPL", "iex", q,
                                       rvol_fn=lambda: D(5))

    def test_baseline_is_accepted(self):
        decision = self.run_setup(venue_snapshot(self.venue))
        self.assertTrue(decision.accepted, decision.to_dict())
        self.assertEqual(decision.intent["mode"], "paper")

    def test_session_and_mode_guards(self):
        cases = {
            "live_mode_forbidden": lambda s: s.update(mode="live"),
            "session_eligibility_unconfirmed": lambda s: s.update(session="x"),
            "session_ineligible": lambda s: s["session"].update(date="2026-10-15"),
            "session_vwap_unavailable": lambda s: s.update(session_vwap=None),
            "no_completed_5m_bar_today": lambda s: s.update(bars_5m=[
                dict(r, start=(datetime.fromisoformat(r["start"]) - timedelta(days=1)).isoformat())
                for r in s["bars_5m"]]),
        }
        for reason, mutate in cases.items():
            snap = venue_snapshot(self.venue)
            mutate(snap)
            with self.subTest(reason=reason):
                decision = self.run_setup(snap)
                self.assertFalse(decision.accepted)
                self.assertEqual(decision.reasons[0], reason)
        snap = venue_snapshot(self.venue)
        snap["session"]["is_trading_day"] = False
        self.assertEqual(self.run_setup(snap).reasons[0], "session_eligibility_unconfirmed")

    def test_price_outside_profile(self):
        strategy = replace(self.strategy, min_price=D("500"), max_price=D("1000"))
        self.assertEqual(self.run_setup(venue_snapshot(self.venue), strategy).reasons[0], "price_outside_profile")

    def test_sub_cent_ask_never_enters_below_ask(self):
        snap = venue_snapshot(self.venue, ask="101.365")
        strategy = _Override(self.strategy, entry_chase_pct=D(0))
        decision = self.run_setup(snap, strategy)
        self.assertTrue(decision.accepted, decision.to_dict())
        self.assertEqual(D(decision.intent["entry_limit"]), D("101.365"))

    def test_zero_stop_distance_is_refused(self):
        strategy = _Override(self.strategy, stop_pct=D(1))
        decision = self.run_setup(venue_snapshot(self.venue), strategy)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reasons[0], "invalid_stop_distance")
        self.assertFalse(decision.intent)


if __name__ == "__main__":
    unittest.main()
