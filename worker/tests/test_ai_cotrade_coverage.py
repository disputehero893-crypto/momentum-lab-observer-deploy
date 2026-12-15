"""Offline guard coverage for momentum/ai_cotrade.py build_ai_intent (paper only).

Uses the injected FakeVenue snapshot (invented DEMO-* market data, no
transport call) and a read-only view over the reviewed StrategyConfig so a
single attribute can be changed per case. Never builds an order or opens a
socket. See COVERAGE.md "AI cotrade intent guards".
"""
from dataclasses import replace
from decimal import Decimal
import tempfile
import unittest

from momentum.ai_advisor import Signal
from momentum.ai_cotrade import build_ai_intent
from momentum.strategy import load_strategy
from worker_fakes import FakeVenue, armed_config


class CfgView:
    """Read-through view of a StrategyConfig with a few overridden attributes."""

    def __init__(self, base, **overrides):
        self._base = base
        self._overrides = overrides

    def __getattr__(self, name):
        if name in self._overrides:
            return self._overrides[name]
        return getattr(self._base, name)


class CotradeGuardTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.cfg = armed_config(self.dir.name)
        self.venue = FakeVenue(self.cfg)
        self.strategy = load_strategy(self.cfg.strategy_overrides)
        self.snap = self.venue.snapshot(bid="9.79", ask="9.80")

    def sig(self, **kw):
        base = dict(symbol="DEMO-A", status="ok", call="buy", pattern="pullback", confidence=0.9, price=9.80)
        base.update(kw)
        return Signal(**base)

    def why(self, cfg=None, snapshot=None, signal=None, watchlist=None):
        intent, reason = build_ai_intent(snapshot or self.snap, cfg or self.strategy, signal or self.sig(),
                                         self.cfg.watchlist if watchlist is None else watchlist)
        if reason != "ok":
            self.assertIsNone(intent)
        return reason

    def test_baseline_is_ok(self):
        self.assertEqual(self.why(), "ok")

    def test_gated_preset_needs_opt_in_unless_exploring(self):
        gated = replace(self.strategy.preset_spec, gated=True)
        self.assertEqual(self.why(CfgView(self.strategy, preset_spec=gated)), "gated_preset_disabled")
        self.assertEqual(self.why(CfgView(self.strategy, preset_spec=gated, enable_gated_presets=True)), "ok")

    def test_symbol_outside_preset_universe(self):
        self.assertEqual(self.why(CfgView(self.strategy, allowed_symbols=("DEMO-B",))),
                         "symbol_not_in_preset_universe")
        self.assertEqual(self.why(CfgView(self.strategy, allowed_symbols=())), "ok")   # empty = no filter

    def test_feed_requirements(self):
        iex = replace(self.strategy.preset_spec, required_feed="iex")
        sip = replace(self.strategy.preset_spec, required_feed="sip")
        snap = dict(self.snap, feed="sip", quote=dict(self.snap["quote"], feed="sip"))
        self.assertEqual(self.why(CfgView(self.strategy, preset_spec=iex), snapshot=snap), "liquid_preset_requires_iex")
        self.assertEqual(self.why(CfgView(self.strategy, preset_spec=sip)), "small_cap_requires_sip_feed")

    def test_outside_entry_window(self):
        late = CfgView(self.strategy, trade_start_et="15:00", trade_end_et="15:30")
        self.assertEqual(self.why(late), "outside_entry_window")

    def test_session_date_must_match_today(self):
        session = dict(self.snap["session"], is_trading_day=True, date="2026-10-15")
        self.assertEqual(self.why(snapshot=dict(self.snap, session=session)), "session_ineligible")
        self.assertEqual(self.why(snapshot=dict(self.snap, session="yes")), "session_eligibility_unconfirmed")

    def test_price_outside_preset_range(self):
        self.assertEqual(self.why(CfgView(self.strategy, min_price=Decimal("50"))), "price_outside_preset_range")
        self.assertEqual(self.why(CfgView(self.strategy, max_price=Decimal("5"))), "price_outside_preset_range")

    def test_invalid_stop_distance(self):
        self.assertEqual(self.why(CfgView(self.strategy, tick_size=Decimal("100"))), "invalid_stop_distance")
        self.assertEqual(self.why(CfgView(self.strategy, tick_size=Decimal("-5"))), "invalid_stop_distance")

    def test_signal_without_price_skips_drift_check(self):
        intent, why = build_ai_intent(self.snap, self.strategy, self.sig(price=None, pattern=None),
                                      self.cfg.watchlist)
        self.assertEqual(why, "ok")
        self.assertEqual(intent["reason"], "ai_chart_other")
        self.assertEqual(intent["mode"], "paper")
        self.assertNotIn("qty", intent)

    def test_reward_floor_raises_target(self):
        base, _ = build_ai_intent(self.snap, self.strategy, self.sig(), self.cfg.watchlist)
        wide, _ = build_ai_intent(self.snap, self.strategy, self.sig(), self.cfg.watchlist,
                                  min_reward_r=Decimal("10"))
        self.assertGreater(Decimal(wide["target_price"]), Decimal(base["target_price"]))
        self.assertEqual(wide["stop_price"], base["stop_price"])
        self.assertEqual(wide["setup_id"], base["setup_id"])

    def test_bad_signal_price_is_reported_not_raised(self):
        self.assertTrue(self.why(signal=self.sig(price=-1)).startswith("ai_intent_invalid_input_"))


if __name__ == "__main__":
    unittest.main()
