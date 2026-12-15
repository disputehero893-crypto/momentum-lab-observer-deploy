"""Candle-pattern detector refusal branches. Pure functions; every number is invented.

No network, no clock (bar times are fixed at the fixture session day), no orders.
"""
from dataclasses import replace
from decimal import Decimal
import unittest

from momentum import candle_patterns as cp
from test_candle_patterns import FLAG, HIGHER_LOW, MICRO, ORB, RECLAIM, P1, flat_vwap, replace_row, seq


def last(rows, fn, vwaps=None, params=P1, **seq_options):
    bars = seq(rows, **seq_options)
    return fn(bars, vwaps if vwaps is not None else flat_vwap(bars), len(bars) - 1, params)


class PatternParamsValidationTests(unittest.TestCase):
    def test_bad_parameters_are_refused(self):
        for changes, message in (
                ({"timeframe": "2m"}, "timeframe must be 1m or 5m"),
                ({"timeframe": "1M"}, "timeframe must be 1m or 5m"),
                ({"min_pullback_bars": 0}, "invalid pullback bar range"),
                ({"min_pullback_bars": 4, "max_pullback_bars": 3}, "invalid pullback bar range"),
                ({"max_retrace": Decimal("0")}, "max_retrace must be between 0 and 1"),
                ({"max_retrace": Decimal("1")}, "max_retrace must be between 0 and 1"),
                ({"max_retrace": Decimal("-0.1")}, "max_retrace must be between 0 and 1")):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(ValueError, message):
                    cp.PatternParams(**changes)
        self.assertEqual(cp.PatternParams(timeframe="5m").bar_minutes, 5)
        self.assertEqual(cp.PatternParams().bar_minutes, 1)

    def test_describe_lists_patterns_and_volume_basis(self):
        info = cp.describe()
        self.assertEqual(info["patterns"], list(cp.PATTERN_KINDS))
        self.assertEqual(info["confirmations"], list(cp.CONFIRMATIONS))
        self.assertEqual(info["timeframes"], ["1m", "5m"])
        self.assertIn("same feed", info["volume"])


class CandleHelperEdgeTests(unittest.TestCase):
    def test_zero_range_bar_is_never_a_hammer(self):
        (doji,) = seq([(5.00, 5.00, 5.00, 5.00, 100)])
        self.assertFalse(cp.hammer(doji))

    def test_hammer_at_pullback_low_confirmation(self):
        bars = seq([(5.08, 5.10, 4.90, 5.09, 100), (5.10, 5.11, 5.05, 5.06, 100), (5.06, 5.20, 5.05, 5.12, 100)])
        self.assertIn("hammer_at_pullback_low", cp.confirmations(bars, 2, P1, pullback_low_index=0))
        # Out-of-range or same-bar indexes never count.
        for index in (None, 2, 3, -1):
            with self.subTest(index=index):
                self.assertNotIn("hammer_at_pullback_low", cp.confirmations(bars, 2, P1, pullback_low_index=index))

    def test_mean_volume_and_surge_without_volume_are_unknown(self):
        self.assertIsNone(cp._mean_volume([]))
        quiet = seq([(5, 5.1, 4.9, 5.0, 0)] * 4 + [(5, 5.1, 4.9, 5.0, 300)])
        self.assertIsNone(cp.session_surge(quiet, 4, P1))


class FlagRefusalTests(unittest.TestCase):
    def test_small_impulse_is_refused(self):
        params = replace(P1, min_impulse_pct=Decimal("50"))
        self.assertEqual(last(FLAG, cp.detect_pullback_breakout, params=params),
                         (None, "flag_impulse_too_small"))


class MicroPullbackRefusalTests(unittest.TestCase):
    def test_red_run_is_not_a_run(self):
        rows = replace_row(MICRO, 3, (5.16, 5.17, 5.06, 5.14, 1500))
        rows = replace_row(rows, 4, (5.26, 5.27, 5.13, 5.24, 1800))
        rows = replace_row(rows, 5, (5.36, 5.37, 5.23, 5.34, 2000))
        self.assertEqual(last(rows, cp.detect_micro_pullback), (None, "micro_no_run"))

    def test_run_below_vwap_is_refused(self):
        self.assertEqual(last(MICRO, cp.detect_micro_pullback, vwaps=flat_vwap(seq(MICRO), "5.20")),
                         (None, "micro_run_below_vwap"))

    def test_small_run_is_refused(self):
        params = replace(P1, micro_min_run_pct=Decimal("50"))
        self.assertEqual(last(MICRO, cp.detect_micro_pullback, params=params), (None, "micro_run_too_small"))

    def test_pause_under_vwap_is_refused(self):
        vwaps = [Decimal("5.00")] * len(MICRO)
        vwaps[6] = Decimal("5.32")      # pause low is 5.30
        self.assertEqual(last(MICRO, cp.detect_micro_pullback, vwaps=vwaps), (None, "micro_pause_broke_vwap"))

    def test_trigger_must_close_over_the_pause_high(self):
        rows = replace_row(MICRO, 7, (5.31, 5.34, 5.30, 5.33, 3000))
        self.assertEqual(last(rows, cp.detect_micro_pullback), (None, "micro_waiting_close_above_trigger"))


class OpeningRangeRefusalTests(unittest.TestCase):
    def test_range_with_missing_minutes_is_refused(self):
        self.assertEqual(last(ORB, cp.detect_opening_range_breakout, minutes=2), (None, "orb_range_has_gaps"))

    def test_breakout_after_the_window_is_refused(self):
        params = replace(P1, orb_end="09:35")
        self.assertEqual(last(ORB, cp.detect_opening_range_breakout, params=params), (None, "orb_after_window"))

    def test_breakout_under_vwap_is_refused(self):
        self.assertEqual(last(ORB, cp.detect_opening_range_breakout, vwaps=flat_vwap(seq(ORB), "5.30")),
                         (None, "orb_below_vwap"))


class VwapReclaimRefusalTests(unittest.TestCase):
    def test_chop_around_vwap_is_refused(self):
        params = replace(P1, reclaim_max_crosses=1)
        self.assertEqual(last(RECLAIM, cp.detect_vwap_reclaim, params=params), (None, "reclaim_vwap_chop"))

    def test_reclaim_without_volume_surge_is_refused(self):
        params = replace(P1, min_session_surge=Decimal("100"))
        self.assertEqual(last(RECLAIM, cp.detect_vwap_reclaim, params=params), (None, "reclaim_no_volume_surge"))


class HigherLowRefusalTests(unittest.TestCase):
    def test_higher_low_under_vwap_is_refused(self):
        self.assertEqual(last(HIGHER_LOW, cp.detect_higher_low_breakout, vwaps=flat_vwap(seq(HIGHER_LOW), "5.09")),
                         (None, "higher_low_below_vwap"))

    def test_level_already_broken_is_refused(self):
        rows = replace_row(HIGHER_LOW, 5, (5.10, 5.24, 5.09, 5.23, 900))  # bounce high is 5.22
        self.assertEqual(last(rows, cp.detect_higher_low_breakout), (None, "higher_low_already_broken"))

    def test_higher_low_without_volume_surge_is_refused(self):
        params = replace(P1, min_session_surge=Decimal("100"))
        self.assertEqual(last(HIGHER_LOW, cp.detect_higher_low_breakout, params=params),
                         (None, "higher_low_no_volume_surge"))


if __name__ == "__main__":
    unittest.main()
