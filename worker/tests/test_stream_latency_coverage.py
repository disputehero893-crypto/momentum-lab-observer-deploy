"""Offline edge-case coverage for momentum.stream_latency (paper only).

Pure functions and an injected fake monotonic clock only: no sockets, no
credentials, no broker, no order placement.
"""
import unittest

from momentum.stream_latency import (STAGES, TradeTrace, latency_summary,
                                     percentile)


def _clock(*values):
    it = iter(values)
    return lambda: next(it)


class TradeTraceEdgeTests(unittest.TestCase):
    def test_nonmonotonic_timestamp_is_refused_and_not_recorded(self):
        t = TradeTrace("paper-nm", clock_ns=_clock(2_000_000, 1_000_000))
        t.mark("received")
        with self.assertRaisesRegex(ValueError, "nonmonotonic timestamp"):
            t.mark("parsed")
        self.assertEqual(t.stages_ns, {"received": 2_000_000})

    def test_equal_timestamps_are_allowed(self):
        t = TradeTrace("paper-eq", clock_ns=_clock(5, 5))
        t.mark("received")
        t.mark("parsed")
        self.assertEqual(t.duration_ms("received", "parsed"), 0)

    def test_unknown_stage_does_not_read_the_clock(self):
        def boom():
            raise AssertionError("clock read for an unknown stage")
        t = TradeTrace("paper-unk", clock_ns=boom)
        with self.assertRaisesRegex(ValueError, "unknown stage"):
            t.mark("made_up")
        self.assertEqual(t.stages_ns, {})

    def test_all_stages_in_order(self):
        t = TradeTrace("paper-all",
                       clock_ns=_clock(*[i * 1_000_000 for i in range(len(STAGES))]))
        for stage in STAGES:
            t.mark(stage)
        self.assertEqual(t.duration_ms("received", "exit_filled"),
                         float(len(STAGES) - 1))


class PercentileEdgeTests(unittest.TestCase):
    def test_fraction_out_of_range(self):
        for bad in (-0.01, 1.01):
            with self.assertRaisesRegex(ValueError, "fraction out of range"):
                percentile([1.0, 2.0], bad)

    def test_negative_duration(self):
        with self.assertRaisesRegex(ValueError, "negative duration"):
            percentile([1.0, -0.5], 0.5)

    def test_bounds_and_nearest_rank(self):
        values = [30.0, 10.0, 20.0, 40.0]
        self.assertEqual(percentile(values, 0), 10.0)
        self.assertEqual(percentile(values, 1), 40.0)
        self.assertEqual(percentile(values, 0.5), 20.0)
        self.assertEqual(percentile(values, 0.51), 30.0)

    def test_empty_short_circuits_before_fraction_check(self):
        self.assertIsNone(percentile([], 5))


class LatencySummaryTests(unittest.TestCase):
    def test_mixed_complete_and_missing(self):
        a = TradeTrace("paper-a", clock_ns=_clock(0, 4_000_000))
        a.mark("received")
        a.mark("acknowledged")
        b = TradeTrace("paper-b", clock_ns=_clock(0, 10_000_000))
        b.mark("received")
        b.mark("acknowledged")
        c = TradeTrace("paper-c", clock_ns=_clock(0))
        c.mark("received")
        self.assertEqual(latency_summary([a, b, c], "received", "acknowledged"),
                         {"samples": 2, "missing": 1, "p50_ms": 4.0,
                          "p95_ms": 10.0, "p99_ms": 10.0})

    def test_empty_trace_list(self):
        self.assertEqual(latency_summary([], "received", "parsed"),
                         {"samples": 0, "missing": 0, "p50_ms": None,
                          "p95_ms": None, "p99_ms": None})


if __name__ == "__main__":
    unittest.main()
