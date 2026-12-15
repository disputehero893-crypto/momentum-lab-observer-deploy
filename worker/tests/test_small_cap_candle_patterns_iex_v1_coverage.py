"""small_cap_candle_patterns_iex_v1 edge cases. PAPER ONLY, pure in-memory engine.

Offline: synthetic scanner/float/news providers, invented bars, no broker, no
network. The engine only returns Decision objects; nothing here submits orders.
"""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import unittest

from momentum import small_cap_candle_patterns_iex_v1 as cv
from momentum.candle_patterns import PatternSignal
from momentum.risk import RiskConfig
from momentum.ross_cameron_small_cap_v1 import Catalyst
from day_trade_fixtures import DAY, at, bar
from test_small_cap_candle_patterns_iex_v1 import P, SYM, engine, providers, row

EXPLORE = replace(P, paper_exploration_enabled=True)


def signal(trigger, stop_low, timeframe="1m", kind="bull_flag"):
    return PatternSignal(kind, timeframe, 0, Decimal(trigger), Decimal(stop_low), ("green_close",))


def candidate(e, symbol=SYM):
    e.candidates[symbol] = row(symbol)
    return e


class ParamsValidationTests(unittest.TestCase):
    def test_remaining_param_refusals(self):
        for kw in ({"paper_exploration_enabled": "yes"}, {"paper_exploration_enabled": 1},
                   {"min_price": Decimal("0")}, {"min_price": Decimal("5"), "max_price": Decimal("5")},
                   {"timeframes": ()}, {"timeframes": ("15m",)}, {"timeframes": ("1m", "1h")},
                   {"watch_policy": "everything"}, {"opening_range_guard": "true"}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                cv.CandleIexV1Params(**kw)

    def test_exploration_gate_still_refuses_a_non_positive_or_non_finite_price(self):
        for last in ("0", "-1", "Infinity"):
            with self.subTest(last=last):
                ok, reasons, info = cv.candidate_gate(row(last=last), None, None, at(10, 0), EXPLORE)
                self.assertFalse(ok)
                self.assertEqual(reasons, ["invalid_candidate_price"])
                self.assertIn("float_unknown", info["legacy_filter_reasons"])
        ok, reasons, _ = cv.candidate_gate(row(), None, None, at(10, 0), EXPLORE)
        self.assertTrue(ok, reasons)
        # Pinned (not fixed): a NaN scanner price raises at the price-band comparison
        # before any gate result is produced (the error propagates; never a candidate).
        with self.assertRaises(ArithmeticError):
            cv.candidate_gate(row(last="NaN"), None, None, at(10, 0), EXPLORE)


class EngineSetupTests(unittest.TestCase):
    def test_invalid_paper_account_budget_refused(self):
        e = engine(params=EXPLORE)
        for equity, bp in (("0", "100"), ("-5", "100"), ("100", "-1"), ("NaN", "100"), ("100", "Infinity")):
            with self.subTest(equity=equity, bp=bp), self.assertRaises(ValueError):
                e.set_paper_account(equity=equity, buying_power=bp)
        self.assertIsNone(e._paper_equity)
        e.set_paper_account(equity="1000", buying_power="0")
        self.assertEqual(e._paper_buying_power, Decimal("0"))

    def test_blocked_engine_never_scans(self):
        class CountingScanner:
            name = "synthetic"
            calls = 0

            def scan(self, as_of):
                CountingScanner.calls += 1
                return [row()]

        e = engine(providers=providers(), data_feed="delayed_sip")
        e.providers = replace(e.providers, gainers_scanner=CountingScanner())
        self.assertEqual(e.refresh_candidates(at(9, 40)), {})
        self.assertEqual(CountingScanner.calls, 0)
        self.assertEqual(e.candidates, {})

    def test_refresh_reads_fresh_news_catalyst_for_legacy_gate(self):
        news = Catalyst(SYM, "SMCP synthetic headline", at(9, 0), "synthetic")
        e = engine(providers=providers(news={SYM: news}))
        log = e.refresh_candidates(at(9, 40))
        self.assertTrue(log[SYM]["passed"], log)
        self.assertTrue(log[SYM]["fresh_catalyst"])
        self.assertEqual(log[SYM]["catalyst"]["source"], "synthetic")
        self.assertTrue(e.catalysts[SYM])


class OnBarEdgeTests(unittest.TestCase):
    def test_on_bar_needs_a_session(self):
        e = cv.SmallCapCandlePatternsIexV1(RiskConfig(), providers())
        with self.assertRaisesRegex(RuntimeError, "start_session first"):
            e.on_bar(bar(SYM, 9, 40, 5, 5.1, 4.9, 5.05))

    def test_unknown_timeframe_refused(self):
        e = engine()
        with self.assertRaisesRegex(ValueError, "timeframe must be 1m or 5m"):
            e.on_bar(bar(SYM, 9, 40, 5, 5.1, 4.9, 5.05), "15m")

    def test_premarket_bar_rejected_outside_regular_session(self):
        e = engine()
        out = e.on_bar(bar(SYM, 8, 0, 5, 5.1, 4.9, 5.05))
        self.assertEqual(out[0].reasons, ("outside_regular_session",))
        self.assertEqual(out[0].metrics["timeframe"], "1m")

    def test_duplicate_bar_rejected(self):
        e = candidate(engine())
        b = bar(SYM, 9, 40, 5, 5.1, 4.9, 5.05)
        e.on_bar(b)
        out = e.on_bar(b)
        self.assertEqual(out[0].reasons, ("duplicate_or_out_of_order_bar",))

    def test_disabled_timeframe_is_skipped(self):
        e = candidate(engine(params=replace(P, timeframes=("1m",))))
        out = e.on_bar(bar(SYM, 9, 40, 5, 5.1, 4.9, 5.05), "5m")
        self.assertEqual([x.reasons for x in out], [("timeframe_not_enabled",)])
        self.assertFalse(e.pending)

    def test_exploration_requires_a_rising_close(self):
        e = candidate(engine(params=EXPLORE))
        first = e.on_bar(bar(SYM, 9, 40, 5.0, 5.1, 4.9, 5.05))
        self.assertIn(("movement_history_missing",), [x.reasons for x in first])
        out = e.on_bar(bar(SYM, 9, 41, 5.05, 5.08, 4.95, 5.00))
        self.assertIn(("momentum_not_rising",), [x.reasons for x in out])
        self.assertFalse(any(x.accepted for x in out))


class AdmitEdgeTests(unittest.TestCase):
    def test_after_entry_cutoff(self):
        e = candidate(engine())
        late = bar(SYM, 15, 55, 5.20, 5.26, 5.18, 5.24)
        self.assertEqual(e.admit(signal("5.25", "5.15"), late).reasons, ("after_entry_cutoff",))

    def test_daily_trade_cap(self):
        e = candidate(engine())
        e.counters.campaigns_total = P.max_trades_per_day
        b = bar(SYM, 9, 40, 5.20, 5.26, 5.18, 5.24)
        self.assertEqual(e.admit(signal("5.25", "5.15"), b).reasons, ("daily_trade_cap",))

    def test_stop_above_entry_is_invalid(self):
        e = candidate(engine())
        b = bar(SYM, 9, 40, 5.20, 5.26, 5.18, 5.20)
        self.assertEqual(e.admit(signal("5.25", "6.00"), b).reasons, ("invalid_stop_or_entry",))

    def test_stop_too_tight_for_iex_noise(self):
        e = candidate(engine())
        b = bar(SYM, 9, 40, 5.20, 5.26, 5.18, 5.20)
        out = e.admit(signal("5.25", "5.24"), b)
        self.assertEqual(out.reasons, ("stop_too_tight_for_iex_noise",))
        self.assertEqual(out.metrics["risk_per_share"], "0.02")

    def test_entry_extended_past_trigger(self):
        e = candidate(engine())
        b = bar(SYM, 9, 40, 5.05, 5.12, 5.02, 5.11)   # close-confirmed entry 5.11, trigger 5.00, stop 4.95
        self.assertEqual(e.admit(signal("5.00", "4.96"), b).reasons, ("entry_extended_past_trigger",))

    def test_exploration_without_paper_account_budget(self):
        e = candidate(engine(params=EXPLORE))
        b = bar(SYM, 9, 40, 5.20, 5.26, 5.18, 5.24)
        self.assertEqual(e.admit(signal("5.25", "5.15"), b).reasons, ("paper_account_budget_missing",))
        self.assertFalse(e.pending)

    def test_zero_quantity_when_daily_loss_budget_is_spent(self):
        e = candidate(engine())
        e.counters.realized_pnl = "-74.99"
        b = bar(SYM, 9, 40, 5.20, 5.26, 5.18, 5.24)
        self.assertEqual(e.admit(signal("5.25", "5.15"), b).reasons, ("zero_quantity_under_limits",))
        self.assertFalse(e.pending)


class ExitEdgeTests(unittest.TestCase):
    def open_position(self, e, qty, entry="5.00", stop="4.90"):
        e.pending[SYM] = {"stop": Decimal(stop), "entry": Decimal(entry), "qty": qty, "kind": "bull_flag",
                          "expires_at": at(10, 0)}
        e.on_entry_filled(SYM, qty, entry, at(9, 40))

    def test_single_share_target_exits_in_full(self):
        e = engine()
        self.open_position(e, 1)
        out = e.on_bar(bar(SYM, 9, 41, 5.05, 5.25, 5.01, 5.22))
        self.assertEqual((out[0].intent["reason"], out[0].intent["qty"]), ("first_target_full", 1))
        self.assertEqual(out[0].intent["side"], "sell")

    def test_exploration_manage_clears_three_loss_halt(self):
        e = engine(params=EXPLORE)
        e.counters.halted_reason = "three_consecutive_losses"
        self.assertEqual(e.manage(at(9, 45), {}), [])
        self.assertIsNone(e.counters.halted_reason)

    def test_full_exit_beyond_daily_loss_halts(self):
        e = engine()
        self.open_position(e, 100, stop="4.10")
        self.assertEqual(e.on_exit_filled(SYM, 100, "4.20", at(9, 45)), Decimal("-80.00"))
        self.assertEqual(e.counters.halted_reason, "daily_loss_limit")
        self.assertEqual(e.counters.consecutive_losses, 1)

    def test_excursion_summary_failure_returns_empty(self):
        e = engine()
        self.open_position(e, 10)
        self.assertEqual(e.excursion_summary(SYM, "5.00", 10, exit_price="not-a-price"), {})
        self.assertIsInstance(e.excursion_summary(SYM, "5.00", 10, exit_price="5.10"), dict)


if __name__ == "__main__":
    unittest.main()
