"""Offline tests for momentum/stream_benchmark.py (opt-in Alpaca stream benchmark CLI).

Tests only. No sockets, no network, no keys, no orders:
- observe_stream is always replaced by a fake that calls the collector
  synchronously and returns frame/event counts; the real receiver is never
  reached, so no websocket or credential lookup happens.
- Coroutines are driven without an asyncio event loop (a selector loop needs
  socket.socketpair() for its self-pipe, which run_kernel_offline.py blocks).
  run_sync() fails loudly if a coroutine ever really suspends.
- asyncio.run in main() is replaced by run_sync for the same reason.
- The wall clock (datetime.now) is pinned so source-age buckets are exact.
"""
import contextlib
import io
import json
import runpy
import sys
import unittest
import warnings
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from momentum import stream_benchmark
from momentum.stream_benchmark import benchmark, main, summarize

NOW = datetime(2026, 12, 11, 15, 0, 0, tzinfo=timezone.utc)


class _FixedDatetime(datetime):
    calls = []

    @classmethod
    def now(cls, tz=None):
        cls.calls.append(tz)
        return NOW


def run_sync(coro):
    """Run a never-suspending coroutine to completion without an event loop."""
    try:
        coro.send(None)
    except StopIteration as done:
        return done.value
    coro.close()
    raise AssertionError("coroutine suspended; tests must not perform real I/O")


def event_aged(ms):
    """A stream event whose exchange timestamp is `ms` milliseconds before NOW."""
    return SimpleNamespace(source_at=NOW - timedelta(milliseconds=ms))


class FakeObserve:
    """Stands in for stream_receiver.observe_stream; records how it was called."""

    def __init__(self, deliveries, frames=None, events=None):
        self.deliveries = deliveries  # list of (event, timing)
        self.frames = frames
        self.events = events
        self.calls = []

    async def __call__(self, market, symbols, on_event, *, max_messages=100, **kwargs):
        self.calls.append({"market": market, "symbols": list(symbols),
                           "max_messages": max_messages, "kwargs": kwargs})
        for event, timing in self.deliveries:
            on_event(event, timing)
        return {"frames": self.frames if self.frames is not None else max_messages,
                "events": self.events if self.events is not None else len(self.deliveries)}


def run_benchmark(fake, market="stocks", symbols=("AAPL",), frames=5):
    _FixedDatetime.calls = []
    with patch.object(stream_benchmark, "observe_stream", fake), \
            patch.object(stream_benchmark, "datetime", _FixedDatetime):
        return run_sync(benchmark(market, list(symbols), frames))


class SummarizeTests(unittest.TestCase):
    def test_empty_samples_report_none_percentiles(self):
        self.assertEqual(summarize([]), {"samples": 0, "p50_ms": None,
                                         "p95_ms": None, "p99_ms": None})

    def test_single_sample_is_every_percentile(self):
        self.assertEqual(summarize([7.5]), {"samples": 1, "p50_ms": 7.5,
                                            "p95_ms": 7.5, "p99_ms": 7.5})

    def test_nearest_rank_percentiles_on_unsorted_input(self):
        samples = list(range(100, 0, -1))  # 100..1, unsorted on purpose
        self.assertEqual(summarize(samples), {"samples": 100, "p50_ms": 50,
                                              "p95_ms": 95, "p99_ms": 99})
        self.assertEqual(samples[0], 100, "summarize must not reorder the caller's list")

    def test_negative_sample_is_refused_by_percentile(self):
        # benchmark() clamps ages at 0, but decode_ms is passed through as-is.
        with self.assertRaisesRegex(ValueError, "negative duration"):
            summarize([1.0, -0.1])


class BenchmarkTests(unittest.TestCase):
    def test_report_shape_and_receiver_call(self):
        fake = FakeObserve([(event_aged(10), {"decode_ms": 0.25}),
                            (event_aged(30), {"decode_ms": 0.75})], frames=4, events=2)
        report = run_benchmark(fake, market="crypto", symbols=("BTC/USD", "ETH/USD"), frames=4)
        self.assertEqual(fake.calls, [{"market": "crypto", "symbols": ["BTC/USD", "ETH/USD"],
                                       "max_messages": 4, "kwargs": {}}])
        self.assertEqual(set(report), {"market", "symbols", "frames", "events",
                                       "decode_latency", "source_age", "stale_events",
                                       "future_events", "note"})
        self.assertEqual(report["market"], "crypto")
        self.assertEqual(report["symbols"], ["BTC/USD", "ETH/USD"])
        self.assertEqual((report["frames"], report["events"]), (4, 2))
        self.assertEqual(report["decode_latency"], {"samples": 2, "p50_ms": 0.25,
                                                    "p95_ms": 0.75, "p99_ms": 0.75})
        self.assertEqual(report["source_age"], {"samples": 2, "p50_ms": 10.0,
                                                "p95_ms": 30.0, "p99_ms": 30.0})
        self.assertEqual((report["stale_events"], report["future_events"]), (0, 0))
        self.assertIn("order execution not measured", report["note"])
        self.assertIn("clock sync", report["note"])
        # Wall clock is read in UTC once per event.
        self.assertEqual(_FixedDatetime.calls, [timezone.utc, timezone.utc])

    def test_no_events_gives_empty_summaries(self):
        report = run_benchmark(FakeObserve([], frames=3, events=0), frames=3)
        self.assertEqual(report["frames"], 3)
        self.assertEqual(report["events"], 0)
        for key in ("decode_latency", "source_age"):
            self.assertEqual(report[key], {"samples": 0, "p50_ms": None,
                                           "p95_ms": None, "p99_ms": None})
        self.assertEqual((report["stale_events"], report["future_events"]), (0, 0))

    def test_age_buckets_and_exact_boundaries(self):
        ages = {
            -5000: "future", -1000.001: "future",
            -1000: "kept_as_zero", -0.5: "kept_as_zero",
            0: "kept", 2000: "kept",
            2000.001: "stale", 60000: "stale",
        }
        fake = FakeObserve([(event_aged(ms), {"decode_ms": 1.0}) for ms in ages])
        report = run_benchmark(fake)
        self.assertEqual(report["future_events"], 2)
        self.assertEqual(report["stale_events"], 2)
        # Every event still contributes a decode sample, even stale/future ones.
        self.assertEqual(report["decode_latency"]["samples"], 8)
        # Kept ages: -1000 and -0.5 clamp to 0, plus 0 and 2000.
        self.assertEqual(report["source_age"]["samples"], 4)
        self.assertEqual(report["source_age"]["p50_ms"], 0)
        self.assertEqual(report["source_age"]["p99_ms"], 2000.0)
        self.assertEqual(report["events"], 8)

    def test_slightly_future_events_clamp_to_zero_not_negative(self):
        fake = FakeObserve([(event_aged(-999), {"decode_ms": 0.1})])
        report = run_benchmark(fake)
        self.assertEqual(report["source_age"], {"samples": 1, "p50_ms": 0,
                                                "p95_ms": 0, "p99_ms": 0})
        self.assertEqual(report["future_events"], 0)

    def test_frames_and_events_come_from_receiver_not_local_counts(self):
        fake = FakeObserve([(event_aged(1), {"decode_ms": 0.1})], frames=9, events=17)
        report = run_benchmark(fake, frames=9)
        self.assertEqual((report["frames"], report["events"]), (9, 17))
        self.assertEqual(report["decode_latency"]["samples"], 1)

    def test_receiver_error_propagates(self):
        async def failing(*_args, **_kwargs):
            raise ValueError("invalid market or watchlist")
        with patch.object(stream_benchmark, "observe_stream", failing):
            with self.assertRaisesRegex(ValueError, "invalid market or watchlist"):
                run_sync(benchmark("stocks", ["AAPL"], 1))

    def test_naive_source_timestamp_raises_type_error(self):
        # Pinned current behavior: the receiver always yields aware UTC times;
        # a naive timestamp would not be tolerated by the subtraction.
        naive = SimpleNamespace(source_at=NOW.replace(tzinfo=None))
        with self.assertRaises(TypeError):
            run_benchmark(FakeObserve([(naive, {"decode_ms": 0.1})]))

    def test_negative_decode_timing_raises_from_summary(self):
        # Pinned: decode_ms is not clamped; monotonic receiver timings are never negative.
        with self.assertRaisesRegex(ValueError, "negative duration"):
            run_benchmark(FakeObserve([(event_aged(1), {"decode_ms": -1.0})]))

    def test_report_has_no_secret_or_order_fields(self):
        report = run_benchmark(FakeObserve([(event_aged(5), {"decode_ms": 0.2})]))
        text = json.dumps(report, sort_keys=True).lower()
        for word in ("key", "secret", "token", "order_id", "client_order", "password"):
            self.assertNotIn(word, text)


class MainTests(unittest.TestCase):
    def _main(self, argv, report=None):
        report = report if report is not None else {"b": 2, "a": 1}
        seen = []

        async def fake_benchmark(market, symbols, frames):
            seen.append((market, symbols, frames))
            return report

        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "argv", ["stream_benchmark", *argv]), \
                patch.object(stream_benchmark, "benchmark", fake_benchmark), \
                patch.object(stream_benchmark.asyncio, "run", run_sync), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                result = main()
                code = None
            except SystemExit as exc:
                result, code = None, exc.code
        return result, code, out.getvalue(), err.getvalue(), seen

    def test_prints_sorted_json_and_passes_arguments(self):
        result, code, out, err, seen = self._main(
            ["--market", "stocks", "--symbols", "AAPL", "MSFT", "--frames", "12"])
        self.assertIsNone(code)
        self.assertIsNone(result)
        self.assertEqual(seen, [("stocks", ["AAPL", "MSFT"], 12)])
        self.assertEqual(out, '{"a": 1, "b": 2}\n')
        self.assertEqual(err, "")

    def test_default_frames_is_50(self):
        _, code, _, _, seen = self._main(["--market", "crypto", "--symbols", "BTC/USD"])
        self.assertIsNone(code)
        self.assertEqual(seen, [("crypto", ["BTC/USD"], 50)])

    def test_frame_bounds_inclusive(self):
        for frames in ("1", "1000"):
            _, code, _, _, seen = self._main(
                ["--market", "stocks", "--symbols", "AAPL", "--frames", frames])
            self.assertIsNone(code, frames)
            self.assertEqual(seen, [("stocks", ["AAPL"], int(frames))])

    def test_out_of_range_frames_exit_2_before_benchmark(self):
        for frames in ("0", "-1", "1001", "10000"):
            _, code, out, err, seen = self._main(
                ["--market", "stocks", "--symbols", "AAPL", "--frames", frames])
            self.assertEqual(code, 2, frames)
            self.assertEqual(seen, [], frames)
            self.assertEqual(out, "")
            self.assertIn("frames must be 1 through 1000", err)

    def test_argument_errors_exit_2_before_benchmark(self):
        cases = (
            [],                                                 # missing both
            ["--market", "stocks"],                             # missing symbols
            ["--symbols", "AAPL"],                              # missing market
            ["--market", "forex", "--symbols", "EUR_USD"],      # not a choice
            ["--market", "stocks", "--symbols"],                # empty symbol list
            ["--market", "stocks", "--symbols", "AAPL", "--frames", "ten"],
        )
        for argv in cases:
            _, code, out, _, seen = self._main(argv)
            self.assertEqual(code, 2, argv)
            self.assertEqual(seen, [], argv)
            self.assertEqual(out, "", argv)

    def test_end_to_end_with_fake_receiver(self):
        fake = FakeObserve([(event_aged(100), {"decode_ms": 0.5}),
                            (event_aged(5000), {"decode_ms": 0.5})], frames=2)
        out = io.StringIO()
        with patch.object(sys, "argv", ["stream_benchmark", "--market", "stocks",
                                        "--symbols", "AAPL", "--frames", "2"]), \
                patch.object(stream_benchmark, "observe_stream", fake), \
                patch.object(stream_benchmark, "datetime", _FixedDatetime), \
                patch.object(stream_benchmark.asyncio, "run", run_sync), \
                contextlib.redirect_stdout(out):
            main()
        self.assertEqual(fake.calls[0]["max_messages"], 2)
        report = json.loads(out.getvalue())
        self.assertEqual(report["frames"], 2)
        self.assertEqual(report["events"], 2)
        self.assertEqual(report["stale_events"], 1)
        self.assertEqual(report["source_age"]["samples"], 1)
        self.assertEqual(out.getvalue().strip(), json.dumps(report, sort_keys=True))

    def test_python_m_entry_point_runs_main(self):
        # Fresh module execution via runpy; the receiver it imports is the fake.
        fake = FakeObserve([], frames=1, events=0)
        out = io.StringIO()
        with patch.object(sys, "argv", ["stream_benchmark", "--market", "crypto",
                                        "--symbols", "BTC/USD", "--frames", "1"]), \
                patch("momentum.stream_receiver.observe_stream", fake), \
                patch("asyncio.run", run_sync), \
                contextlib.redirect_stdout(out), warnings.catch_warnings():
            # runpy warns that the module is already imported (by this test file).
            warnings.filterwarnings("ignore", category=RuntimeWarning, module="runpy")
            warnings.filterwarnings("ignore", message=".*found in sys.modules.*")
            runpy.run_module("momentum.stream_benchmark", run_name="__main__")
        self.assertEqual(len(fake.calls), 1)
        report = json.loads(out.getvalue())
        self.assertEqual((report["market"], report["frames"], report["events"]),
                         ("crypto", 1, 0))


if __name__ == "__main__":
    unittest.main()
