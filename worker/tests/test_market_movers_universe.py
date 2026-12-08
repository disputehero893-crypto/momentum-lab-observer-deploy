"""DAY_TRADE_WATCH_POLICY=market_movers (Derek 2026-12-08: no watch-side guard rails). Offline only."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit
import json
import tempfile
import unittest

from momentum import small_cap_candle_patterns_iex_v1 as cv
from momentum.alpaca import BrokerError, PaperClient
from momentum.config import Config, ConfigError
from momentum.day_trade_data import (AlpacaMarketMoversScanner, AlpacaMoversScanner, MARKET_MOVERS_POLICY,
                                     build_provider_set)
from momentum.day_trade_session import DayTradeEquitySession, scanner_picks_payload
from momentum.journal import Journal
from momentum.risk import RiskConfig
from momentum.ross_cameron_small_cap_v1 import ProviderSet, ScannerRow
from day_trade_fixtures import DAY, at
from test_candle_patterns import seq
from test_day_trade_session import LEDGER, NOW, Broker, PatternEngine, config
from test_nov30_tuning_fixes import PROD_SHAPE

MOVERS = cv.CandleIexV1Params(watch_policy="market_movers")


def srow(symbol, last, pct="0", rvol="0", rank=1):
    return ScannerRow(symbol=symbol, last=Decimal(last), prior_close=Decimal(last), pct_change=Decimal(pct),
                      rvol=Decimal(rvol), premarket_high=None, rank=rank)


class CountingFloat:
    name = "float"

    def __init__(self):
        self.calls = 0

    def float_shares(self, symbol, as_of):
        self.calls += 1
        return 900_000_000


class CountingNews:
    name = "news"

    def __init__(self):
        self.calls = 0

    def latest_catalyst(self, symbol, as_of):
        self.calls += 1
        return None


class ListScanner:
    name = "list"

    def __init__(self, rows, sources=None):
        self.rows, self.sources = rows, sources or {}

    def scan(self, as_of):
        return list(self.rows)


class ConfigAndHashTests(unittest.TestCase):
    def test_default_is_legacy_and_hash_unchanged(self):
        base = Config.from_env(PROD_SHAPE)
        explicit = Config.from_env({**PROD_SHAPE, "DAY_TRADE_WATCH_POLICY": "small_cap_gates"})
        self.assertEqual(base.day_trade_watch_policy, "small_cap_gates")
        self.assertEqual(base.review_hash(), explicit.review_hash())

    def test_market_movers_is_hashed_and_invalid_values_refused(self):
        base = Config.from_env(PROD_SHAPE)
        movers = Config.from_env({**PROD_SHAPE, "DAY_TRADE_WATCH_POLICY": "market_movers"})
        self.assertEqual(movers.day_trade_watch_policy, "market_movers")
        self.assertNotEqual(base.review_hash(), movers.review_hash())
        self.assertEqual(movers.public()["day_trade_watch_policy"], "market_movers")
        self.assertFalse(movers.public()["live_execution_supported"])
        with self.assertRaises(ConfigError):
            Config.from_env({**PROD_SHAPE, "DAY_TRADE_WATCH_POLICY": "everything"})

    def test_legacy_profile_config_id_unchanged(self):
        self.assertEqual(cv.CandleIexV1Params().config_id,
                         cv.CandleIexV1Params(watch_policy="small_cap_gates").config_id)
        self.assertNotEqual(cv.CandleIexV1Params().config_id, MOVERS.config_id)
        with self.assertRaises(ValueError):
            cv.CandleIexV1Params(watch_policy="nope")


class WatchGateTests(unittest.TestCase):
    def test_large_cap_with_no_float_no_news_and_down_day_is_watched(self):
        # ANT (Nasdaq since 2026-11-19) at ~$113.80, down 1.6%: every legacy gate fails.
        ok, reasons, info = cv.candidate_gate(srow("ANT", "113.80", pct="-1.6"), None, None, at(10, 0), MOVERS)
        self.assertTrue(ok, reasons)
        self.assertEqual(reasons, [])
        self.assertIn("price_outside_2_20", info["legacy_filter_reasons"])
        self.assertIn("float_unknown", info["legacy_filter_reasons"])
        legacy_ok, legacy_reasons, _ = cv.candidate_gate(srow("ANT", "113.80", pct="-1.6"), None, None,
                                                         at(10, 0), cv.CandleIexV1Params())
        self.assertFalse(legacy_ok)
        self.assertIn("float_unknown", legacy_reasons)

    def test_missing_price_never_excludes(self):
        ok, reasons, _ = cv.candidate_gate(srow("NEWCO", "0"), None, None, at(10, 0), MOVERS)
        self.assertTrue(ok, reasons)

    def test_float_provider_not_required(self):
        scanner = ListScanner([])
        self.assertEqual(cv.provider_blockers(ProviderSet(gainers_scanner=scanner), "iex",
                                              watch_policy="market_movers"), [])
        self.assertEqual(cv.provider_blockers(ProviderSet(gainers_scanner=scanner), "iex"), ["float_provider_missing"])
        self.assertEqual(cv.provider_blockers(ProviderSet(), "iex", watch_policy="market_movers"),
                         ["gainers_scanner_missing"])

    def test_refresh_watches_every_row_without_float_or_news_lookups(self):
        floats, news = CountingFloat(), CountingNews()
        rows = [srow("NVDA", "180", "2.1", rank=1), srow("ANT", "113.8", "-1.6", rank=2),
                srow("MOBXW", "0.0388", "71.7", rank=3), srow("SPWR", "3.10", "25", rank=4)]
        scanner = ListScanner(rows, {"ANT": ("actives_trades", "actives_volume")})
        e = cv.SmallCapCandlePatternsIexV1(RiskConfig(), ProviderSet(float_provider=floats, catalyst_provider=news,
                                                                     gainers_scanner=scanner), params=MOVERS)
        e.start_session(DAY)
        log = e.refresh_candidates(at(10, 0))
        self.assertEqual(set(e.candidates), {"NVDA", "ANT", "MOBXW", "SPWR"})
        self.assertTrue(all(row["passed"] for row in log.values()))
        self.assertEqual((floats.calls, news.calls), (0, 0))
        self.assertEqual(log["ANT"]["sources"], ["actives_trades", "actives_volume"])

    def test_entry_above_twenty_dollars_is_not_rejected_but_order_controls_hold(self):
        from momentum.candle_patterns import PatternSignal
        bar = seq([(113.20, 113.85, 113.10, 113.79, 5000)], symbol="ANT", start=(10, 0))[0]
        signal = PatternSignal("bull_flag", "1m", 0, Decimal("113.80"), Decimal("112.90"), ("green_close",))
        for params, expect_entry in ((MOVERS, True), (cv.CandleIexV1Params(), False)):
            with self.subTest(policy=params.watch_policy):
                e = cv.SmallCapCandlePatternsIexV1(RiskConfig(), ProviderSet(
                    float_provider=CountingFloat(), gainers_scanner=ListScanner([srow("ANT", "113.8")])),
                    params=params)
                e.start_session(DAY)
                decision = e.admit(signal, bar)
                if expect_entry:
                    self.assertTrue(decision.accepted, decision.reasons)
                    intent = decision.intent
                    self.assertGreater(Decimal(intent["entry_limit"]), Decimal("20"))
                    # Order controls unchanged: <= $25 planned risk and <= $1,000 notional.
                    self.assertLessEqual(intent["qty"] * Decimal(intent["entry_limit"]), Decimal("1000"))
                    planned = intent["qty"] * (Decimal(intent["entry_limit"]) - Decimal(intent["stop_price"]))
                    self.assertLessEqual(planned, Decimal("25"))
                else:
                    self.assertEqual(decision.reasons, ("price_outside_2_20",))


class FakeData:
    def __init__(self, updated="2026-11-23T15:10:00Z"):
        self.updated, self.urls = updated, []

    def __call__(self, url, headers, timeout):
        self.urls.append(url)
        parts = urlsplit(url)
        q = {k: v[0] for k, v in parse_qs(parts.query).items()}
        if parts.path == "/v1beta1/screener/stocks/movers":
            body = {"last_updated": self.updated, "market_type": "stocks",
                    "gainers": [{"symbol": "COPR.WS", "price": 0.65, "change": 0.6, "percent_change": 1341.2},
                                {"symbol": "MYND", "price": 2.93, "change": 1.93, "percent_change": 193.0}],
                    "losers": [{"symbol": "IMUX", "price": 1.25, "change": -6.45, "percent_change": -83.8}]}
        elif parts.path == "/v1beta1/screener/stocks/most-actives":
            names = ["NVDA", "ANT", "MYND"] if q["by"] == "trades" else ["AUID", "ANT", "SOXL"]
            body = {"last_updated": self.updated,
                    "most_actives": [{"symbol": s, "volume": 1000, "trade_count": 10} for s in names]}
        elif parts.path == "/v2/stocks/snapshots":
            body = {s: {"latestTrade": {"p": 113.8 if s == "ANT" else 50},
                        "prevDailyBar": {"c": 115.65 if s == "ANT" else 49},
                        "dailyBar": {"t": "2026-11-23T05:00:00Z", "v": 10}}
                    for s in q["symbols"].split(",") if s != "SOXL"}
        elif parts.path == "/v2/stocks/bars":
            body = {"bars": {}}
        else:
            raise AssertionError(url)
        return 200, json.dumps(body).encode()


class MarketMoversScannerTests(unittest.TestCase):
    def scanner(self, data):
        return AlpacaMarketMoversScanner("k", "s", transport=data, clock=lambda: 0.0)

    def test_merges_gainers_losers_and_most_actives_without_filters(self):
        data = FakeData()
        rows = self.scanner(data).scan(datetime(2026, 11, 23, 15, 10, 30, tzinfo=timezone.utc))
        symbols = [r.symbol for r in rows]
        self.assertEqual(symbols, ["NVDA", "COPR.WS", "AUID", "IMUX", "ANT", "MYND", "SOXL"])
        self.assertEqual([r.rank for r in rows], list(range(1, 8)))
        ant = rows[symbols.index("ANT")]
        self.assertEqual(ant.last, Decimal("113.8"))
        self.assertLess(ant.pct_change, 0)
        soxl = rows[symbols.index("SOXL")]   # no IEX snapshot: still watched, price unknown
        self.assertEqual(soxl.last, Decimal("0"))
        self.assertTrue(all(urlsplit(u).hostname == "data.alpaca.markets" for u in data.urls))
        self.assertTrue(all("feed=iex" in u for u in data.urls if "/v2/stocks/" in u))
        self.assertNotIn("sip", " ".join(data.urls))

    def test_previous_session_list_is_skipped(self):
        scanner = self.scanner(FakeData(updated="2026-11-20T20:59:00Z"))
        self.assertEqual(scanner.scan(datetime(2026, 11, 23, 14, 0, tzinfo=timezone.utc)), [])
        self.assertEqual(scanner.status()["last_skip"], "movers_unavailable_or_stale")

    def test_build_provider_set_policy(self):
        env = {"DAY_TRADE_DATA_PROVIDERS_ENABLED": "true", "ALPACA_API_KEY": "k", "ALPACA_SECRET_KEY": "s",
               "FMP_API_KEY": "f"}
        movers = build_provider_set(env, watch_policy="market_movers")
        self.assertIsInstance(movers.gainers_scanner, AlpacaMarketMoversScanner)
        self.assertIsNone(movers.float_provider)
        self.assertIsNone(movers.catalyst_provider)
        legacy = build_provider_set(env)
        self.assertIsInstance(legacy.gainers_scanner, AlpacaMoversScanner)
        self.assertIsNotNone(legacy.float_provider)
        self.assertTrue(MARKET_MOVERS_POLICY)


class PicksPayloadTests(unittest.TestCase):
    def test_ranked_payload_keeps_up_to_200_rows_with_sources(self):
        log = {f"S{i:03d}": {"passed": True, "reasons": [], "rank": i, "sources": ["gainers"],
                             "pct_change": Decimal("1.5"), "tradable": True} for i in range(1, 251)}
        payload = scanner_picks_payload(log, scanned_at=NOW, profile="p", watch_policy="market_movers")
        self.assertEqual(payload["scanned_symbols"], 200)
        self.assertEqual(payload["total_scanned"], 250)
        self.assertEqual(payload["picks"][0]["symbol"], "S001")
        self.assertEqual(payload["picks"][0]["sources"], ["gainers"])
        self.assertEqual(payload["watch_policy"], "market_movers")
        legacy = scanner_picks_payload(log, scanned_at=NOW, profile="p")
        self.assertEqual(legacy["scanned_symbols"], 50)
        self.assertNotIn("watch_policy", legacy)


class AssetBroker(Broker):
    def __init__(self):
        super().__init__()
        self.asset_reads = []

    def request(self, method, url, headers, payload):
        path = urlsplit(url).path
        if path.startswith("/v2/assets/"):
            symbol = path.rsplit("/", 1)[1]
            self.asset_reads.append(symbol)
            if symbol == "FAIL":
                raise BrokerError("Alpaca HTTP 503", 503)
            return {"symbol": symbol, "class": "us_equity", "status": "active", "tradable": symbol != "BADW"}
        return super().request(method, url, headers, payload)


class MoversSessionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = config(self.tmp.name, day_trade_watch_policy="market_movers")
        self.broker = AssetBroker()
        self.client = PaperClient(self.cfg, transport=self.broker.request, clock=lambda: self.broker.now)
        self.journal = Journal(self.cfg.db_path, sample_seconds=0, min_free_bytes=0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_large_cap_mover_trades_without_float_and_untradable_is_dropped(self):
        rows = [srow("BADW", "0.05", "70", rank=1), srow("FAIL", "4", "12", rank=2), srow("ANT", "113.8", "-1.6", rank=3)]
        providers = ProviderSet(gainers_scanner=ListScanner(rows))
        engine = PatternEngine(RiskConfig(), providers, data_feed="iex", params=MOVERS)
        session = DayTradeEquitySession(self.cfg, self.client, self.journal, providers=providers, engine=engine,
                                        clock=lambda: self.broker.now)
        self.assertEqual(session.blockers, [])
        out = session.cycle(execute=True, session_ledger=LEDGER)
        self.assertTrue(out["active"], out)
        self.assertEqual(sorted(self.broker.asset_reads), ["ANT", "BADW", "FAIL"])
        self.assertNotIn("BADW", engine.candidates)
        self.assertIn("FAIL", engine.candidates)        # lookup failure is unknown, not excluded
        self.assertIn("not_tradable_on_alpaca", engine.scan_log["BADW"]["reasons"])
        event = session.take_scan_event()
        self.assertEqual(event["watch_policy"], "market_movers")
        self.assertEqual([p["symbol"] for p in event["picks"]], ["BADW", "FAIL", "ANT"])
        self.assertEqual(out["orders_submitted"], 1, out)   # one stock position at a time (order control)
        self.assertIn(self.broker.posts[0]["symbol"], {"FAIL", "ANT"})
        # Answers are cached for the day; only the failed (unknown) lookup is retried.
        self.broker.now = NOW + timedelta(seconds=61)
        session.cycle(execute=True, session_ledger={**LEDGER, "as_of": self.broker.now.isoformat()})
        self.assertEqual(sorted(self.broker.asset_reads), ["ANT", "BADW", "FAIL", "FAIL"])

    def test_no_orders_without_execution(self):
        providers = ProviderSet(gainers_scanner=ListScanner([srow("ANT", "113.8", rank=1)]))
        engine = PatternEngine(RiskConfig(), providers, data_feed="iex", params=MOVERS)
        session = DayTradeEquitySession(self.cfg, self.client, self.journal, providers=providers, engine=engine,
                                        clock=lambda: self.broker.now)
        out = session.cycle(execute=False, session_ledger=LEDGER)
        self.assertIn("stock_paper_execution_not_armed", out["entry_blockers"])
        self.assertEqual(self.broker.posts, [])


if __name__ == "__main__":
    unittest.main()
