"""Opening-range guard edge cases (draft af8e0f6a). PAPER ONLY, pure functions, no I/O.

Every number is invented. The guard never changes which movers are scanned or
watched; these tests only exercise its entry decision helpers.
"""
from decimal import Decimal
import unittest

from momentum import movers_opening_range_guard as org
from momentum.ross_cameron_small_cap_v1 import ScannerRow
from day_trade_fixtures import at, bar

SYM = "GAPR"


def minutes(start_mm, end_mm, o, h, l, c, hh=9):
    return [bar(SYM, hh, mm, o, h, l, c) for mm in range(start_mm, end_mm)]


def row(prior="5.00", pmh=None):
    return ScannerRow(symbol=SYM, last=Decimal("5.25"), prior_close=Decimal(prior), pct_change=Decimal("5"),
                      rvol=Decimal("3"), premarket_high=None if pmh is None else Decimal(pmh), rank=1)


class GapPctEdgeTests(unittest.TestCase):
    def test_unparseable_prices_give_no_gap(self):
        self.assertIsNone(org.gap_pct("not-a-price", "5.00"))
        self.assertIsNone(org.gap_pct("5.00", "five"))
        self.assertIsNone(org.gap_pct(object(), "5.00"))

    def test_non_finite_or_non_positive_prior_gives_no_gap(self):
        for prior, first in (("NaN", "5"), ("Infinity", "5"), ("5", "Infinity"), ("5", "NaN"),
                             ("0", "5"), ("-1", "5")):
            with self.subTest(prior=prior, first=first):
                self.assertIsNone(org.gap_pct(prior, first))
        self.assertEqual(org.gap_pct("5", "5.5"), Decimal("10"))


class EvaluateEdgeTests(unittest.TestCase):
    def test_sub_penny_opening_range_low_gives_no_valid_stop(self):
        bars = minutes(30, 45, "0.01", "0.02", "0.01", "0.01")
        res = org.evaluate(now=at(9, 50), entry=Decimal("0.01"), stop=Decimal("0.005"),
                           one_minute_bars=bars, current_bar=bars[-1])
        self.assertEqual(res.reject, "invalid_opening_range_stop")
        self.assertEqual(res.stop, Decimal("0.005"))       # caller's stop returned unchanged
        self.assertEqual(res.size_multiplier, Decimal(1))
        self.assertEqual(res.info["opening_range_low"], "0.01")   # stop would be 0.00
        self.assertNotIn("guard_stop", res.info)

    def test_without_opening_range_stop_the_min_distance_floor_still_applies(self):
        params = org.OpeningRangeGuardParams(stop_at_opening_range_low=False)
        bars = minutes(30, 45, "0.01", "0.02", "0.01", "0.01")
        res = org.evaluate(now=at(9, 50), entry=Decimal("0.01"), stop=Decimal("0.009"),
                           one_minute_bars=bars, current_bar=bars[-1], params=params)
        self.assertEqual(res.reject, "invalid_opening_range_stop")

    def test_unparseable_market_cap_is_treated_as_unknown(self):
        bars = minutes(30, 45, "5.50", "5.60", "5.40", "5.55")
        for cap in ("unknown", object(), [300]):
            with self.subTest(cap=cap):
                res = org.evaluate(now=at(9, 50), entry=Decimal("5.65"), stop=Decimal("5.45"),
                                   one_minute_bars=bars, current_bar=bars[-1], row=row("5.00"),
                                   market_cap_usd=cap)
                self.assertIsNone(res.reject)
                self.assertIsNone(res.info["market_cap_usd"])
                self.assertFalse(res.info["market_cap_known"])
                # 10% gap and unknown cap -> small-cap gapper, half size (before the 10:00 ET cutoff).
                self.assertTrue(res.info["small_cap_gapper"])
                self.assertEqual(res.size_multiplier, Decimal("0.5"))
                self.assertNotIn("full_size_market_cap_preferred", res.info)

    def test_unparseable_prior_close_means_no_gap_and_full_size(self):
        bars = minutes(30, 45, "5.50", "5.60", "5.40", "5.55")
        bad_row = ScannerRow(symbol=SYM, last=Decimal("5.25"), prior_close="n/a", pct_change=Decimal("5"),
                             rvol=Decimal("3"))
        res = org.evaluate(now=at(10, 30), entry=Decimal("5.65"), stop=Decimal("5.45"),
                           one_minute_bars=bars, current_bar=bars[-1], row=bad_row)
        self.assertIsNone(res.reject)
        self.assertIsNone(res.info["gap_pct"])
        self.assertFalse(res.info["small_cap_gapper"])
        self.assertEqual(res.size_multiplier, Decimal(1))

    def test_scaled_qty_floors(self):
        self.assertEqual(org.scaled_qty(7, Decimal("0.5")), 3)
        self.assertEqual(org.scaled_qty(1, Decimal("0.5")), 0)


if __name__ == "__main__":
    unittest.main()
