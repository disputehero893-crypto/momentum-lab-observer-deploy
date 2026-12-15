"""First-pullback strategy edge cases. PAPER ONLY, pure functions, no I/O.

All market data are the invented `valid_snapshot` fixture from test_strategy
(symbol DEMO, synthetic "demo" feed) with single fields changed. The strategy
only returns Decision objects; it has no broker capability.
"""
from decimal import Decimal
import unittest

from momentum.models import Bar, InputError
from momentum.presets import LIQUID_IEX_UNIVERSE, PRESET_LIQUID_IEX_V1, PRESET_LIQUID_MOMENTUM_V2
from momentum.strategy import StrategyConfig, evaluate_setup, load_strategy, lookup_same_clock_volume_median
from test_strategy import experimental, valid_snapshot


def set_bar(snapshot, index, op, hi, lo, cl):
    snapshot["bars"][index].update(open=op, high=hi, low=lo, close=cl)


class ConfigRefusalTests(unittest.TestCase):
    def assert_refused(self, message, **kw):
        with self.assertRaisesRegex(ValueError, message):
            StrategyConfig(**kw)

    def test_flag_types_must_be_booleans(self):
        self.assert_refused("paper_exploration_enabled must be a boolean", paper_exploration_enabled=1)
        self.assert_refused("Preset flags must be booleans", requires_float_catalyst="false")
        self.assert_refused("Preset flags must be booleans", enable_gated_presets=0)
        self.assert_refused("Impulse shape flags must be booleans", require_strict_rising=None)
        self.assert_refused("Impulse shape flags must be booleans", require_target_within_impulse_peak=1)

    def test_unknown_preset_and_preset_mismatches(self):
        self.assert_refused("^Unsupported strategy preset: not_a_preset$", preset="not_a_preset")
        self.assert_refused("preset/requires_float_catalyst mismatch", requires_float_catalyst=True)

    def test_symbol_list_bounds(self):
        eleven = tuple(f"SYM{chr(65 + i)}" for i in range(11))
        self.assert_refused("at most 10 uppercase symbols", allowed_symbols=eleven)
        self.assert_refused("at most 10 uppercase symbols", allowed_symbols=("aapl",))
        self.assert_refused("at most 10 uppercase symbols", allowed_symbols="AAPL")
        self.assert_refused("allowed_symbols must be unique", allowed_symbols=["AAPL", "AAPL"])
        # Exploration lifts the ten-symbol cap only.
        self.assertEqual(StrategyConfig(paper_exploration_enabled=True, allowed_symbols=eleven).allowed_symbols, eleven)

    def test_empty_liquid_universe_falls_back_to_the_reviewed_symbols(self):
        self.assertEqual(StrategyConfig(allowed_symbols=()).allowed_symbols, LIQUID_IEX_UNIVERSE)
        self.assertEqual(load_strategy({"preset": PRESET_LIQUID_IEX_V1, "allowed_symbols": []}).allowed_symbols,
                         LIQUID_IEX_UNIVERSE)
        self.assertEqual(experimental(allowed_symbols=()).allowed_symbols, ())

    def test_green_impulse_bars_must_fit_the_impulse_window(self):
        self.assert_refused("min_green_impulse_bars must be within the impulse window", min_green_impulse_bars=4)

    def test_entry_window_must_parse(self):
        for value in ("noon", 1200):
            with self.subTest(value=value):
                self.assert_refused("^Invalid entry window$", entry_end_et=value)

    def test_momentum_v2_settings_are_complete_and_bounded(self):
        def refused(message, **changes):
            with self.assertRaisesRegex(ValueError, message):
                load_strategy({"preset": PRESET_LIQUID_MOMENTUM_V2, **changes})

        self.assertTrue(load_strategy({"preset": PRESET_LIQUID_MOMENTUM_V2}).is_momentum_v2)
        refused("requires every momentum setting", stop_pct=None)
        refused("requires every momentum setting", max_entries_per_day=None)
        refused("^stop_pct must be a fraction below 0.10$", stop_pct="0.1")
        refused("^trail_pct must be a fraction below 0.10$", trail_pct="0.25")
        refused("^min_close_position must be <= 1$", min_close_position="1.01")
        refused("^Per-symbol entries cannot exceed daily entries$",
                max_entries_per_day=2, max_entries_per_symbol_per_day=3)


class SameClockMedianTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = valid_snapshot()
        self.bar = Bar.from_dict(self.snapshot["bars"][2], "demo")  # 09:32 ET impulse bar

    def lookup(self, data):
        self.snapshot["same_clock_volume_median"] = data
        return lookup_same_clock_volume_median(self.snapshot, self.bar, "demo")

    def assert_code(self, data, code):
        with self.assertRaises(InputError) as caught:
            self.lookup(data)
        self.assertEqual(caught.exception.code, code)

    def test_feed_and_clock_keys(self):
        self.assertEqual(self.lookup({"feed": "demo", "medians": {"09:32:00": 2400}}), Decimal(2400))
        self.assertEqual(self.lookup({"feed": "demo", "medians": {"09:32": "1800"}}), Decimal(1800))
        self.assert_code({"feed": "iex", "medians": {"09:32:00": 2400}}, "mixed_feed")
        self.assert_code({"feed": "demo", "medians": {}}, "same_clock_volume_median_missing")
        self.assert_code({"feed": "demo", "medians": [["09:32:00", 2400]]}, "same_clock_volume_median_missing")
        self.assert_code({"feed": "demo", "medians": {"09:33:00": 2400}}, "same_clock_volume_median_missing")

    def test_setup_reports_median_refusals_as_rejections(self):
        cfg = experimental(impulse_vol_vs_same_clock_median=Decimal("1.2"))
        self.snapshot["same_clock_volume_median"] = {"feed": "iex", "medians": {"09:32:00": 10}}
        result = evaluate_setup(self.snapshot, cfg)
        self.assertFalse(result.accepted)
        self.assertEqual(result.reasons, ("mixed_feed",))


class ImpulseAndPullbackShapeTests(unittest.TestCase):
    def reasons(self, snapshot, cfg=None):
        result = evaluate_setup(snapshot, cfg or experimental())
        self.assertFalse(result.accepted, result.to_dict())
        self.assertIsNone(result.intent)
        return result.reasons

    def test_relaxed_impulse_small_green_body(self):
        snapshot = valid_snapshot()
        set_bar(snapshot, 0, "5.70", "5.91", "5.68", "5.71")
        self.assertEqual(self.reasons(snapshot, experimental(require_strict_rising=False)), ("impulse_body_too_small",))

    def test_relaxed_impulse_needs_enough_green_bars(self):
        snapshot = valid_snapshot()
        set_bar(snapshot, 0, "5.89", "5.91", "5.68", "5.70")
        self.assertEqual(self.reasons(snapshot, experimental(require_strict_rising=False)), ("impulse_not_rising",))

    def test_relaxed_impulse_must_close_above_its_first_close(self):
        snapshot = valid_snapshot()
        set_bar(snapshot, 0, "5.70", "6.42", "5.68", "6.40")
        set_bar(snapshot, 1, "5.80", "6.12", "5.78", "6.10")
        set_bar(snapshot, 2, "6.00", "6.50", "6.00", "6.30")
        self.assertEqual(self.reasons(snapshot, experimental(require_strict_rising=False)), ("impulse_not_rising",))

    def test_pullback_close_cannot_rise(self):
        snapshot = valid_snapshot()
        set_bar(snapshot, 4, "6.35", "6.36", "6.29", "6.30")
        self.assertEqual(self.reasons(snapshot), ("pullback_shape_invalid",))

    def test_strict_pullback_high_cannot_rise(self):
        snapshot = valid_snapshot()
        set_bar(snapshot, 4, "6.49", "6.49", "6.23", "6.24")
        self.assertEqual(self.reasons(snapshot), ("pullback_shape_invalid",))
        relaxed = evaluate_setup(snapshot, experimental(require_strict_rising=False))
        self.assertNotIn("pullback_shape_invalid", relaxed.reasons)


class ExplorationEdgeTests(unittest.TestCase):
    cfg = StrategyConfig(paper_exploration_enabled=True)

    def evaluate(self, snapshot):
        return evaluate_setup(snapshot, self.cfg)

    def test_baseline_is_accepted(self):
        result = self.evaluate(valid_snapshot())
        self.assertTrue(result.accepted, result.reasons)
        self.assertEqual(result.intent["mode"], "paper")

    def test_before_the_regular_session(self):
        snapshot = valid_snapshot()
        early = "2026-10-16T13:29:30+00:00"
        snapshot["now"] = early
        snapshot["quote"].update(timestamp=early, received_at=early)
        self.assertEqual(self.evaluate(snapshot).reasons, ("outside_regular_session",))

    def test_mixed_feed(self):
        snapshot = valid_snapshot()
        snapshot["feed"] = snapshot["quote"]["feed"] = "sip"
        self.assertEqual(self.evaluate(snapshot).reasons, ("mixed_feed",))

    def test_out_of_order_history(self):
        snapshot = valid_snapshot()
        snapshot["bars"][-2], snapshot["bars"][-1] = snapshot["bars"][-1], snapshot["bars"][-2]
        self.assertEqual(self.evaluate(snapshot).reasons, ("invalid_movement_history",))

    def test_falling_bars_and_quote_below_last_close(self):
        snapshot = valid_snapshot()
        snapshot["quote"].update(bid="6.20", ask="6.21")
        self.assertEqual(self.evaluate(snapshot).reasons, ("momentum_not_rising",))

    def test_penny_low_uses_half_the_low_as_stop(self):
        snapshot = valid_snapshot()
        set_bar(snapshot, 3, "6.46", "6.48", "0.01", "6.28")
        set_bar(snapshot, 4, "6.28", "6.29", "0.01", "6.24")
        result = self.evaluate(snapshot)
        self.assertTrue(result.accepted, result.reasons)
        self.assertEqual(Decimal(result.intent["stop_price"]), Decimal("0.005"))
        self.assertGreater(Decimal(result.intent["target_price"]), Decimal(result.intent["entry_limit"]))


if __name__ == "__main__":
    unittest.main()
