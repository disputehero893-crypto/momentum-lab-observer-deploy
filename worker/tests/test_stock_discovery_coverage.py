"""Stock discovery edge cases. PAPER / RESEARCH ONLY, fully offline.

No sockets: the reader gets an in-memory transport or an in-memory opener in
place of urllib. Synthetic FAKE credentials, invented snapshot values. The
reader is GET-only; every transport test asserts no POST/DELETE/PATCH.
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock
import unittest

from momentum import stock_discovery as sd
from test_stock_discovery import build, snapshots

MUTATING = {"POST", "DELETE", "PATCH", "PUT"}


def config(**kw):
    base = dict(mode="paper", api_key="FAKE_KEY", api_secret="FAKE_SECRET", data_feed="iex")
    base.update(kw)
    return SimpleNamespace(**base)


class Response:
    def __init__(self, body):
        self.body = body
        self.reads = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, size):
        self.reads.append(size)
        return self.body


class Opener:
    """In-memory replacement for the urllib opener (never opens a socket)."""

    def __init__(self, body):
        self.body = body
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request.get_method(), request.full_url, timeout))
        return Response(self.body)


class HelperEdgeTests(unittest.TestCase):
    def test_redirects_are_refused(self):
        with self.assertRaisesRegex(sd.StockDiscoveryError, "^market_discovery_unavailable$"):
            sd._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://example.invalid/")

    def test_instant_rejects_wrong_type_and_oversized_text(self):
        for value in (None, 1700000000, b"2026-10-19T13:30:09Z", "2" * 65):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Invalid screener time"):
                sd._instant(value)

    def test_default_universe_when_none(self):
        self.assertEqual(sd._universe(None), sd.DEFAULT_UNIVERSE)

    def test_numeric_text_length_bounds(self):
        for raw in ("", "1" + "0" * 48):
            with self.subTest(raw=raw), self.assertRaisesRegex(ValueError, "Invalid numeric size"):
                sd._decimal(raw)

    def test_count_over_bound_refused(self):
        self.assertEqual(sd._count(str(10**18)), str(10**18))
        for value in (str(10**18 + 1), "9999999999999999999"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Unbounded count"):
                sd._count(value)


class ProjectionEdgeTests(unittest.TestCase):
    def test_bar_without_string_time_is_invalid(self):
        for stamp in (None, 1700000000):
            raw = snapshots()
            raw["ABC"]["dailyBar"] = {**raw["ABC"]["dailyBar"], "t": stamp}
            with self.subTest(stamp=stamp):
                result = build(raw)
                self.assertEqual(result["movers"]["status"], "unavailable")
                self.assertEqual(result["movers"]["reason"], "screener_response_invalid")
                self.assertEqual(result["most_actives"]["rows"], [])
        with self.assertRaisesRegex(ValueError, "Missing bar time"):
            sd._bar_close_volume_time({"c": "1", "v": 1})

    def test_oversized_snapshot_map_is_invalid(self):
        one = snapshots()["MSFT"]
        raw = {f"S{i}": one for i in range(sd.MAX_SYMBOLS + 1)}
        result = build(raw)
        self.assertEqual(result["movers"]["reason"], "screener_response_invalid")
        self.assertEqual(result["movers"]["gainers"], [])
        ok = build({f"S{i}": one for i in range(sd.MAX_SYMBOLS)})
        self.assertEqual(ok["movers"]["status"], "fresh")

    def test_invalid_maximum_age_refused(self):
        for age in (0, sd.MAX_AGE_SECONDS + 1, 1.5, "60", True):
            with self.subTest(age=age), self.assertRaisesRegex(ValueError, "Invalid maximum age"):
                build(max_age_seconds=age)


class ReaderEdgeTests(unittest.TestCase):
    def test_oversized_response_body_refused(self):
        reader = sd.StockDiscoveryReader(config())
        opener = Opener(b"{" + b" " * sd.MAX_RESPONSE_BYTES + b"}")
        reader._opener = opener
        with self.assertRaises(sd.StockDiscoveryError):
            reader.snapshots(("AAPL",))
        self.assertEqual([r[0] for r in opener.requests], ["GET"])
        self.assertEqual(opener.requests[0][2], 12)

    def test_non_object_json_refused(self):
        reader = sd.StockDiscoveryReader(config())
        for body in (b"[]", b'"AAPL"', b"1"):
            opener = Opener(body)
            reader._opener = opener
            with self.subTest(body=body), self.assertRaises(sd.StockDiscoveryError):
                reader.snapshots(("AAPL",))
            self.assertFalse({r[0] for r in opener.requests} & MUTATING)

    def test_get_refuses_other_paths_and_feeds_before_transport(self):
        calls = []
        reader = sd.StockDiscoveryReader(config(), transport=lambda *a: calls.append(a) or {})
        with self.assertRaises(sd.StockDiscoveryError):
            reader._get("/v1beta1/screener/stocks/movers", {"feed": "iex"})
        for params in ({"feed": "sip"}, {}, {"feed": None}):
            with self.subTest(params=params), self.assertRaises(sd.StockDiscoveryError):
                reader._get(sd.SNAPSHOT_PATH, params)
        self.assertEqual(calls, [])

    def test_tampered_host_constant_refused_before_transport(self):
        calls = []
        reader = sd.StockDiscoveryReader(config(), transport=lambda *a: calls.append(a) or {})
        for host in ("http://data.alpaca.markets", "https://paper-api.alpaca.markets",
                     "https://data.alpaca.markets.example.invalid"):
            with self.subTest(host=host), mock.patch.object(sd, "HOST", host), \
                    self.assertRaises(sd.StockDiscoveryError):
                reader.snapshots(("AAPL",))
        self.assertEqual(calls, [])

    def test_successful_read_is_one_get(self):
        calls = []

        def transport(method, url, headers, body):
            calls.append((method, url, body))
            return snapshots()

        reader = sd.StockDiscoveryReader(config(), transport=transport)
        reader.snapshots(None)
        self.assertEqual([c[0] for c in calls], ["GET"])
        self.assertIsNone(calls[0][2])
        self.assertFalse({c[0] for c in calls} & MUTATING)


class CollectorEdgeTests(unittest.TestCase):
    def test_invalid_collector_max_age_refused(self):
        for age in (0, sd.MAX_AGE_SECONDS + 1, 2.0, None):
            with self.subTest(age=age), self.assertRaisesRegex(ValueError, "Invalid max age"):
                sd.StockDiscoveryCollector(object(), max_age_seconds=age)

    def test_default_universe_and_clock_types(self):
        class Provider:
            def __init__(self):
                self.calls = []

            def snapshots(self, symbols):
                self.calls.append(symbols)
                return snapshots()

        provider = Provider()
        t = datetime(2026, 10, 19, 13, 30, 10, tzinfo=timezone.utc)
        x = sd.StockDiscoveryCollector(provider, clock=lambda: t).collect()
        self.assertEqual(provider.calls, [sd.DEFAULT_UNIVERSE])
        self.assertEqual(x["universe"], list(sd.DEFAULT_UNIVERSE))
        self.assertFalse(x["execution_enabled"])
        self.assertFalse(x["trade_eligible"])


if __name__ == "__main__":
    unittest.main()
