"""Coverage for the research replay harness ``momentum/candle_replay.py`` (tests only, paper only).

Everything here is offline: synthetic bars, a fake HTTP client and a patched
``urlopen``/clock, so no socket is opened, no API key is read from the real
environment and no broker is involved. The module itself never places orders.
"""
import contextlib
import io
import json
import os
import runpy
import tempfile
import unittest
import warnings
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from momentum import candle_patterns as cp
from momentum import candle_replay as cr
from day_trade_fixtures import DAY, bar
from test_candle_patterns import FLAG, seq

SYM = "SMCP"
# FLAG ends in a first_pullback signal: limit 5.31, stop 5.19, 166 shares, target +2R = 5.55.
FILL = (5.31, 5.40, 5.30, 5.38, 2000)
TARGET = (5.38, 5.60, 5.37, 5.55, 3000)


def day_input(bars, *, prior="4.40", avg="2000", floats=None):
    return cr.DayInput(DAY, {SYM: bars}, {SYM: Decimal(prior)}, {SYM: Decimal(avg)},
                       {SYM: 8_000_000} if floats is None else floats)


def reasons(trade):
    return [e["reason"] for e in trade.exits]


class ReplayExitPathTests(unittest.TestCase):
    def test_runner_exits_on_close_below_ema9_after_the_half(self):
        fade = [(5.55, 5.58, 5.48, 5.50, 1500), (5.50, 5.51, 5.42, 5.44, 1500),
                (5.44, 5.45, 5.36, 5.37, 1500), (5.37, 5.38, 5.33, 5.34, 1500)]
        trades, stats = cr.replay_day(day_input(seq(FLAG + [FILL, TARGET] + fade)))
        self.assertEqual(stats["signals"], 1)
        (t,) = trades
        self.assertEqual(reasons(t), ["first_target_half", "runner_close_below_ema9"])
        self.assertEqual([e["qty"] for e in t.exits], [83, 83])
        # runner leaves at that bar's close minus the $0.02 cost allowance, never at the hint
        self.assertEqual(Decimal(t.exits[1]["price"]), Decimal("5.32"))
        self.assertEqual(t.pnl, (Decimal("5.55") - Decimal("5.31")) * 83 + (Decimal("5.32") - Decimal("5.31")) * 83)

    def test_open_position_is_flattened_at_end_of_data(self):
        quiet = [(5.31, 5.34, 5.30, 5.33, 2000), (5.33, 5.35, 5.32, 5.34, 1000)]
        trades, stats = cr.replay_day(day_input(seq(FLAG + quiet)))
        (t,) = trades
        self.assertEqual(t.exits, [{"reason": "end_of_data", "qty": 166, "price": "5.32",
                                    "at": "2026-11-23T09:39:00-05:00"}])
        self.assertEqual(t.pnl, Decimal("0.01") * 166)
        self.assertEqual(stats["halted"], "")

    def test_pending_entry_cancelled_by_engine_after_ttl_counts_unfilled(self):
        bars = seq(FLAG) + [bar(SYM, 9, 45, 5.30, 5.31, 5.28, 5.29, 1000)]  # next bar 8 min later
        trades, stats = cr.replay_day(day_input(bars))
        self.assertEqual((trades, stats["signals"], stats["unfilled"]), ([], 1, 1))

    def test_session_flatten_fills_at_bar_open_minus_cost(self):
        bars = seq(FLAG + [(5.31, 5.34, 5.30, 5.33, 2000)]) + [bar(SYM, 15, 50, 5.40, 5.41, 5.38, 5.39, 1000)]
        trades, stats = cr.replay_day(day_input(bars))
        (t,) = trades
        self.assertEqual(t.exits, [{"reason": "session_flatten", "qty": 166, "price": "5.38",
                                    "at": "2026-11-23T15:50:00-05:00"}])
        self.assertEqual(stats["rejects"].get("after_entry_cutoff"), 1)

    def test_five_minute_mode_fills_only_when_the_bar_opens_at_or_below_limit(self):
        filled, s1 = cr.replay_day(day_input(seq(FLAG + [(5.30, 5.40, 5.29, 5.38, 2000)], minutes=5)),
                                   timeframe="5m")
        self.assertEqual(s1["signals"], 1)
        self.assertEqual((filled[0].timeframe, filled[0].entry), ("5m", Decimal("5.30")))  # min(open, limit)
        self.assertEqual(reasons(filled[0]), ["end_of_data"])
        # same low (trades through the limit) but opens above it: 1m would fill, 5m does not
        gapped, s2 = cr.replay_day(day_input(seq(FLAG + [(5.35, 5.40, 5.29, 5.38, 2000)], minutes=5)),
                                   timeframe="5m")
        self.assertEqual((gapped, s2["signals"], s2["unfilled"]), ([], 1, 1))
        self.assertNotIn("outside_entry_window", s1["rejects"])  # 5m engine starts at 09:30 bucket

    def test_explicit_params_and_risk_config_are_used(self):
        from momentum.risk import RiskConfig
        params = cr.CandleIexV1Params()
        trades, stats = cr.replay_day(day_input(seq(FLAG + [FILL, TARGET])), params=params,
                                      risk_config=RiskConfig())
        self.assertEqual(stats["signals"], 1)
        self.assertEqual(reasons(trades[0]), ["first_target_half", "end_of_data"])


class TradeAndSummaryTests(unittest.TestCase):
    def test_r_multiple_zero_when_no_risk(self):
        t = cr.Trade(SYM, "2026-11-23", "orb", "1m", "x", Decimal("5"), Decimal("5"), 10, pnl=Decimal("3"))
        self.assertEqual((t.risk, t.r_multiple), (0, 0))

    def test_summary_by_pattern_with_wins_and_losses(self):
        def t(sym, day, kind, pnl):
            return cr.Trade(sym, day, kind, "1m", "x", Decimal("5.00"), Decimal("4.90"), 100, pnl=Decimal(pnl))
        trades = [t("A", "d1", "orb", "20"), t("A", "d2", "orb", "-10"), t("B", "d1", "first_pullback", "5")]
        s = cr.summarize(trades)
        self.assertEqual(s["trades"], 3)
        self.assertEqual(s["win_rate"], round(2 / 3, 3))
        self.assertEqual((s["total_r"], s["total_pnl_usd"], s["median_r"]), (1.5, 15.0, 0.5))
        self.assertEqual((s["symbols"], s["days"]), (2, 2))
        self.assertEqual(s["by_pattern"], {"first_pullback": {"trades": 1, "win_rate": 1.0, "avg_r": 0.5},
                                           "orb": {"trades": 2, "win_rate": 0.5, "avg_r": 0.5}})

    def test_caveats_1m_source_has_no_5m_warning(self):
        self.assertFalse(any("5-minute" in c for c in cr.report_caveats("alpaca-iex")))
        self.assertEqual(len(cr.report_caveats("fmp-5m")), len(cr.report_caveats("alpaca-iex")) + 1)


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        return json.dumps(self.payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.sleeps = []
        clock = mock.patch.object(cr, "_time", SimpleNamespace(monotonic=lambda: 100.0, sleep=self.sleeps.append))
        clock.start()
        self.addCleanup(clock.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name)

    def test_cache_hit_skips_network_and_budget(self):
        (self.cache / "a_b.json").write_text(json.dumps({"cached": True}))
        http = cr.Http(cache=self.cache)
        with mock.patch.object(cr, "urlopen", side_effect=AssertionError("no network")):
            self.assertEqual(http.get("https://example.invalid/x", cache_key="a/b"), {"cached": True})
        self.assertEqual((http.calls, self.sleeps), (0, []))

    def test_miss_fetches_once_then_writes_cache(self):
        seen = []

        def fake_urlopen(req, timeout):
            seen.append((req.full_url, req.get_header("X-test"), timeout))
            return _Resp({"rows": [1, 2]})

        http = cr.Http(cache=self.cache)
        with mock.patch.object(cr, "urlopen", side_effect=fake_urlopen):
            self.assertEqual(http.get("https://example.invalid/q", {"X-Test": "1"}, "eod/SMCP"), {"rows": [1, 2]})
            self.assertEqual(http.get("https://example.invalid/q", {"X-Test": "1"}, "eod/SMCP"), {"rows": [1, 2]})
        self.assertEqual(seen, [("https://example.invalid/q", "1", 20)])
        self.assertEqual(json.loads((self.cache / "eod_SMCP.json").read_text()), {"rows": [1, 2]})
        self.assertEqual(http.calls, 1)

    def test_no_cache_key_never_touches_cache_and_rate_limit_waits(self):
        http = cr.Http(per_minute=60)  # 1 s between requests on the fake clock
        with mock.patch.object(cr, "urlopen", return_value=_Resp([1])):
            self.assertEqual(http.get("https://example.invalid/1"), [1])
            self.assertEqual(http.get("https://example.invalid/2"), [1])
        self.assertEqual(self.sleeps, [1.0])  # first slot is "now", second waits one gap
        self.assertEqual(http.calls, 2)
        self.assertEqual(list(self.cache.iterdir()), [])

    def test_retries_transient_errors_with_backoff(self):
        http = cr.Http(cache=self.cache)
        with mock.patch.object(cr, "urlopen", side_effect=[OSError("x"), TimeoutError("y"), _Resp({"ok": 1})]):
            self.assertEqual(http.get("https://example.invalid/r", cache_key="k"), {"ok": 1})
        self.assertEqual(self.sleeps, [2, 5])
        self.assertTrue((self.cache / "k.json").exists())

    def test_gives_up_after_three_attempts_without_echoing_url_or_key(self):
        http = cr.Http(cache=self.cache)
        err = io.StringIO()
        with mock.patch.object(cr, "urlopen", side_effect=OSError("boom")), contextlib.redirect_stderr(err):
            out = http.get("https://example.invalid/r?apikey=SECRET123", cache_key="float_SMCP")
        self.assertIsNone(out)
        self.assertEqual(self.sleeps, [2, 5])
        self.assertEqual(err.getvalue().strip(), "fetch failed (OSError) for float_SMCP")
        self.assertNotIn("SECRET123", err.getvalue())
        self.assertEqual(list(self.cache.iterdir()), [])  # failures are not cached


class FakeHttp:
    """Stands in for ``Http``: answers by cache-key prefix, records every request."""

    def __init__(self, routes):
        self.routes = routes
        self.requests = []
        self.calls = 0

    def get(self, url, headers=None, cache_key=None):
        self.calls += 1
        self.requests.append((url, dict(headers or {}), cache_key))
        for prefix, value in self.routes.items():
            if cache_key.startswith(prefix):
                return value(cache_key) if callable(value) else value
        return None


def eod(rows):
    return [{"date": day.isoformat(), "open": c, "high": h, "low": lo, "close": c, "volume": v}
            for day, c, h, lo, v in rows]


def history(prior_close, high, low, *, base_days=20, volume=2000):
    """``base_days`` flat days before DAY-1, a quiet DAY-1, then DAY with the given high/low."""
    days = [(DAY - timedelta(days=base_days + 1 - k), prior_close, prior_close, prior_close, volume)
            for k in range(base_days)]
    days.append((DAY - timedelta(days=1), prior_close, prior_close * 1.02, prior_close * 0.99, volume))
    days.append((DAY, prior_close, high, low, volume))
    return eod(days)


DISCOVER_ROUTES = {
    "screener_": [{"symbol": s} for s in ("SMCP", "BIGF", "NOFL", "THIN", "PENY", "RICH", "ZERO", "FLAT")]
    + [{"symbol": "BRK.B"}, {"symbol": "AB-C"}, {"symbol": ""}, "junk"],
    "eod_SMCP": history(4.40, 5.40, 4.35) + [{"close": 1}, "junk"],
    "eod_BIGF": history(4.40, 5.40, 4.35),
    "eod_NOFL": history(4.40, 5.40, 4.35),
    "eod_THIN": history(4.40, 5.40, 4.35, base_days=5),      # < 10 prior volumes
    "eod_PENY": history(1.00, 1.50, 0.95),                   # high under $2
    "eod_RICH": history(20.0, 25.0, 21.0),                   # low over $20
    "eod_ZERO": history(0, 5.0, 4.0),                        # prior close 0
    "eod_FLAT": history(4.40, 4.60, 4.35),                   # +4.5% only
    "float_SMCP": [{"floatShares": 8_000_000}],
    "float_BIGF": [{"floatShares": 50_000_000}],
    "float_NOFL": [],
}


class DiscoverTests(unittest.TestCase):
    def test_filters_universe_to_ten_percent_high_days_with_small_float(self):
        http, log = FakeHttp(DISCOVER_ROUTES), []
        out = cr.discover(http, "KEY", DAY - timedelta(days=1), DAY, log=log.append)
        self.assertEqual(out["floats"], {"SMCP": 8_000_000})
        self.assertEqual(out["days"], {"SMCP": [{"day": DAY.isoformat(), "prior_close": "4.4",
                                                 "avg_volume": "2000"}]})
        keys = [k for _, _, k in http.requests]
        self.assertEqual(keys[0], f"screener_{DAY}")
        self.assertNotIn("eod_BRK.B", " ".join(keys))
        self.assertNotIn("AB-C", " ".join(keys))
        self.assertEqual(sorted(k for k in keys if k.startswith("float_")),
                         [f"float_{s}_{DAY}" for s in ("BIGF", "NOFL", "SMCP")])
        self.assertTrue(all("apikey=KEY" in url for url, _, _ in http.requests))
        self.assertEqual(log[0], "screener symbols: 8")
        self.assertEqual(log[-1], "+10%-high symbols: 3; float < 20M: 1; symbol-days: 1")

    def test_empty_or_failed_screener_yields_nothing(self):
        out = cr.discover(FakeHttp({}), "KEY", DAY, DAY, log=lambda _m: None)
        self.assertEqual(out, {"floats": {}, "days": {}})


def fmp_row(hhmm, o, h, l, c, v, day=DAY):
    return {"date": f"{day.isoformat()} {hhmm}:00", "open": o, "high": h, "low": l, "close": c, "volume": v}


class BarFetchTests(unittest.TestCase):
    def test_fmp_5m_bars_keep_only_clean_regular_session_rows_sorted(self):
        rows = [fmp_row("09:35", 5.1, 5.2, 5.0, 5.15, 900), fmp_row("09:30", 5.0, 5.1, 4.9, 5.05, 1000),
                fmp_row("09:25", 5.0, 5.1, 4.9, 5.05, 1),                      # premarket
                fmp_row("16:00", 5.0, 5.1, 4.9, 5.05, 1),                      # after the close
                fmp_row("10:00", 5.0, 5.1, 4.9, 5.05, 1, day=DAY - timedelta(days=1)),  # other day
                {"date": f"{DAY} 09:40:00", "open": 5, "high": 5, "low": 5, "close": 5},  # no volume
                fmp_row("09:45", 0, 5.1, 4.9, 5.0, 1),                         # non-positive price
                fmp_row("09:50", 5.0, 4.95, 4.9, 5.0, 1),                      # high under open
                fmp_row("09:55", 5.0, 5.1, 5.05, 5.08, 1),                     # low above open
                {"open": 1}, "junk"]
        http = FakeHttp({"m5_": rows})
        out = cr.fmp_5m_bars(http, "KEY", SYM, DAY.isoformat())
        self.assertEqual([b.start.strftime("%H:%M") for b in out], ["09:30", "09:35"])
        self.assertTrue(all(isinstance(b, cp.DTBar5) for b in out))
        self.assertEqual((out[0].open, out[0].volume, out[0].end - out[0].start), (Decimal("5.0"), 1000,
                                                                                   timedelta(minutes=5)))
        self.assertEqual(http.requests[0][2], f"m5_{SYM}_{DAY}")
        self.assertEqual(cr.fmp_5m_bars(FakeHttp({}), "KEY", SYM, DAY.isoformat()), [])

    def test_fmp_5m_null_or_text_price_currently_raises(self):
        # Known gap (noted in the PR, not fixed here): only KeyError/TypeError are caught, but
        # d(None) / d("n/a") raise decimal.InvalidOperation, so one bad row aborts the whole fetch.
        for bad in (None, "n/a"):
            http = FakeHttp({"m5_": [fmp_row("09:30", bad, 5.1, 4.9, 5.0, 1)]})
            with self.assertRaises(InvalidOperation):
                cr.fmp_5m_bars(http, "KEY", SYM, DAY.isoformat())

    def test_alpaca_iex_bars_request_and_filtering(self):
        good = {"t": "2026-11-23T14:30:00Z", "o": 5.0, "h": 5.1, "l": 4.9, "c": 5.05, "v": 1000, "vw": 5.02}
        rows = [good,
                {"t": "2026-11-23T14:31:00Z", "o": 5.0, "h": 5.1, "l": 4.9, "c": 5.05},       # missing volume
                {"t": "2026-11-23T14:32:00Z", "o": 5.0, "h": 4.0, "l": 4.9, "c": 5.05, "v": 1},  # inconsistent
                {"t": "2026-11-24T14:30:00Z", "o": 5.0, "h": 5.1, "l": 4.9, "c": 5.05, "v": 1}]  # next day
        http = FakeHttp({"iex1m_": {"bars": rows}})
        headers = {"APCA-API-KEY-ID": "id", "APCA-API-SECRET-KEY": "sec"}
        out = cr.alpaca_iex_bars(http, headers, SYM, DAY.isoformat())
        self.assertEqual(len(out), 1)
        self.assertEqual((out[0].symbol, out[0].close, out[0].vwap), (SYM, Decimal("5.05"), Decimal("5.02")))
        url, sent, key = http.requests[0]
        self.assertTrue(url.startswith(f"{cr.ALPACA_DATA}/v2/stocks/{SYM}/bars?"))
        for part in ("timeframe=1Min", "feed=iex", "adjustment=split", "limit=10000"):
            self.assertIn(part, url)
        self.assertEqual((sent, key), (headers, f"iex1m_{SYM}_{DAY}"))
        self.assertEqual(cr.alpaca_iex_bars(FakeHttp({}), headers, SYM, DAY.isoformat()), [])
        self.assertEqual(cr.alpaca_iex_bars(FakeHttp({"iex1m_": {"bars": None}}), headers, SYM, DAY.isoformat()), [])


class _Out(io.StringIO):
    def reconfigure(self, **_kw):
        pass


def fmp_flag_rows(tail=()):
    rows = []
    for k, (o, h, l, c, v) in enumerate(list(FLAG) + list(tail)):
        t = 30 + 5 * k
        rows.append(fmp_row(f"{9 + t // 60:02d}:{t % 60:02d}", o, h, l, c, v))
    return rows


def iex_flag_rows(tail=()):
    out = []
    for k, (o, h, l, c, v) in enumerate(list(FLAG) + list(tail)):
        out.append({"t": f"2026-11-23T14:{30 + k:02d}:00Z", "o": o, "h": h, "l": l, "c": c, "v": v})
    return out


class MainTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        for k in ("FMP_API_KEY", "ALPACA_API_KEY", "ALPACA_SECRET_KEY"):
            os.environ.pop(k, None)

    def run_main(self, argv, routes=None):
        made = []

        def factory(**kw):
            made.append(kw)
            return FakeHttp(routes or {})

        out, err = _Out(), io.StringIO()
        with mock.patch.object(cr, "Http", side_effect=factory), mock.patch.object(
                cr, "urlopen", side_effect=AssertionError("no network")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cr.main(argv)
        return code, out.getvalue(), err.getvalue(), made

    def test_missing_fmp_key_exits_2_before_any_request(self):
        code, _, err, made = self.run_main(["--start", "2026-11-23", "--end", "2026-11-23"])
        self.assertEqual((code, made), (2, []))
        self.assertIn("FMP_API_KEY is required", err)

    def test_alpaca_source_requires_both_keys(self):
        os.environ["FMP_API_KEY"] = "fmpkey"
        os.environ["ALPACA_API_KEY"] = "id-only"
        code, _, err, _ = self.run_main(["--start", "2026-11-23", "--end", "2026-11-23", "--bars", "alpaca-iex",
                                         "--cache", str(self.tmp / "c")], DISCOVER_ROUTES)
        self.assertEqual(code, 2)
        self.assertIn("ALPACA_API_KEY and ALPACA_SECRET_KEY are required", err)
        self.assertNotIn("id-only", err)

    def test_fmp_5m_end_to_end_writes_report_and_skips_short_days(self):
        os.environ["FMP_API_KEY"] = "fmpkey"
        routes = dict(DISCOVER_ROUTES)
        routes["float_BIGF"] = [{"floatShares": 9_000_000}]                       # second candidate...
        routes["m5_BIGF"] = fmp_flag_rows()[:5]                                    # ...with only 5 bars
        routes["m5_SMCP"] = fmp_flag_rows([(5.30, 5.40, 5.29, 5.38, 2000)])
        report = self.tmp / "out.json"
        code, stdout, err, made = self.run_main(["--start", "2026-11-22", "--end", "2026-11-23",
                                                 "--cache", str(self.tmp / "c"), "--out", str(report)], routes)
        self.assertEqual(code, 0, err)
        self.assertEqual(made, [{"cache": self.tmp / "c"}])
        self.assertTrue((self.tmp / "c").is_dir())
        full = json.loads(report.read_text())
        self.assertEqual((full["bars_source"], full["timeframe"], full["sessions"], full["symbol_days"]),
                         ("fmp-5m", "5m", 1, 1))
        self.assertEqual((full["signals"], full["unfilled_entries"], full["days_halted"]), (1, 0, 0))
        self.assertEqual(full["config_id"], cr.CandleIexV1Params().config_id)
        (trade,) = full["trades"]
        self.assertEqual((trade["symbol"], trade["tf"], trade["entry"], trade["qty"]), ("SMCP", "5m", "5.3", 166))
        self.assertEqual(full["summary"]["trades"], 1)
        self.assertIn("5-minute", full["caveats"][0])
        printed = json.loads(stdout[stdout.index("{\n"):])
        self.assertNotIn("trades", printed)
        self.assertEqual(printed["api_calls"], full["api_calls"])
        self.assertNotIn("fmpkey", stdout + err)

    def test_alpaca_iex_end_to_end_uses_1m_and_sends_headers_only_to_alpaca(self):
        os.environ.update({"FMP_API_KEY": "fmpkey", "ALPACA_API_KEY": "kid", "ALPACA_SECRET_KEY": "sec"})
        routes = dict(DISCOVER_ROUTES)
        routes["iex1m_SMCP"] = {"bars": iex_flag_rows([FILL, TARGET])}
        code, stdout, err, _ = self.run_main(["--start", "2026-11-23", "--end", "2026-11-23", "--bars",
                                              "alpaca-iex", "--cache", str(self.tmp / "c")], routes)
        self.assertEqual(code, 0, err)
        printed = json.loads(stdout[stdout.index("{\n"):])
        self.assertEqual((printed["timeframe"], printed["bars_source"], printed["signals"]), ("1m", "alpaca-iex", 1))
        self.assertEqual(printed["summary"]["by_pattern"]["first_pullback"]["trades"], 1)
        self.assertFalse(any("5-minute" in c for c in printed["caveats"]))
        self.assertFalse(any(p.name == "out.json" for p in self.tmp.iterdir()))  # no --out, no file
        self.assertNotIn("sec", err)

    def test_module_entry_point_exits_with_main_status(self):
        err = io.StringIO()
        with mock.patch("sys.argv", ["candle_replay", "--start", "2026-11-23", "--end", "2026-11-23"]), \
                contextlib.redirect_stdout(_Out()), contextlib.redirect_stderr(err), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            with self.assertRaises(SystemExit) as ctx:
                runpy.run_module("momentum.candle_replay", run_name="__main__")
        self.assertEqual(ctx.exception.code, 2)  # no FMP key in the test env: exits before any request
        self.assertIn("FMP_API_KEY is required", err.getvalue())


if __name__ == "__main__":
    unittest.main()
