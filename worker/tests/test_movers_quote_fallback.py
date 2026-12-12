"""PAPER-ONLY, OBSERVE-ONLY IEX quote fallback on the day-trade / market-movers path
and the liquid momentum sleeve (STOCK_QUOTE_FALLBACK_MODE=observe). Offline only.

The fallback must never submit, size or screen an order, never change which movers
are scanned or watched, and add no API calls."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit
import tempfile
import unittest

from momentum import paper_run_hooks, stock_quote_fallback
from momentum import small_cap_candle_patterns_iex_v1 as cv
from momentum.alpaca import PaperClient
from momentum.config import Config
from momentum.day_trade_session import DayTradeEquitySession
from momentum.journal import Journal
from momentum.risk import RiskConfig
from momentum.ross_cameron_small_cap_v1 import ProviderSet
from momentum.session import PaperSession
from day_trade_fixtures import bar
from test_day_trade_session import LEDGER, NOW, Broker, PatternEngine, config
from test_market_movers_universe import ListScanner, srow
from test_nov30_tuning_fixes import PROD_SHAPE
from test_stock_momentum_v2 import at_now, momentum_config, venue_snapshot
from worker_fakes import FakeVenue

MOVERS = cv.CandleIexV1Params(watch_policy="market_movers")
FORBIDDEN = ("intent", "order", "qty", "entry_limit", "limit_price", "client_order_id")


class _Cfg:
    def __init__(self, mode):
        self.stock_quote_fallback_mode = mode


class QuoteBroker(Broker):
    """Broker fake whose IEX snapshot quote can be fresh, stale, zero or absent."""

    def __init__(self, quote="fresh", trade_age=1):
        super().__init__()
        self.quote_kind = quote
        self.trade_age = trade_age
        self.snapshot_reads = 0
        self.data_reads = 0

    def request(self, method, url, headers, payload):
        path = urlsplit(url).path
        if path.startswith("/v2/stocks/"):
            self.data_reads += 1
        if path == "/v2/stocks/snapshots":
            self.snapshot_reads += 1
            out = super().request(method, url, headers, payload)
            for row in out.values():
                if self.quote_kind == "stale":
                    row["latestQuote"]["t"] = (self.now - timedelta(seconds=120)).isoformat()
                elif self.quote_kind == "zero":
                    row["latestQuote"].update(bp=0, ap=0)
                elif self.quote_kind == "missing":
                    row.pop("latestQuote")
                if self.trade_age is not None:
                    row["latestTrade"] = {"p": "10.08", "s": 100,
                                          "t": (self.now - timedelta(seconds=self.trade_age)).isoformat()}
            return out
        return super().request(method, url, headers, payload)


def bars(n=5, high="10.09", low="9.98"):
    return [bar("ABCD", 9, 50 + k, 10.0, float(high), float(low), 10.05) for k in range(n)]


class ObserveMoversEntryTests(unittest.TestCase):
    def call(self, mode="observe", quote=None, trade_age=1, trade_price="10.08", n_bars=5):
        raw = {} if trade_age is None else {
            "latestTrade": {"p": trade_price, "t": (NOW - timedelta(seconds=trade_age)).isoformat()}}
        return stock_quote_fallback.observe_movers_entry(
            _Cfg(mode), symbol="ABCD", quote=quote, raw_snapshot=raw, bars=bars(n_bars), now=NOW,
            max_quote_age_seconds=Decimal("2"), entry_limit="10.10", watch_policy="market_movers")

    def fresh_quote(self, age=1, bid="10.09", ask="10.10"):
        return {"symbol": "ABCD", "bid": bid, "ask": ask, "timestamp": (NOW - timedelta(seconds=age)).isoformat()}

    def test_off_mode_is_silent(self):
        self.assertIsNone(self.call(mode="off"))
        self.assertIsNone(self.call(mode="off", quote=self.fresh_quote(age=120)))
        self.assertIsNone(stock_quote_fallback.observe_movers_entry(
            object(), symbol="ABCD", quote=None, raw_snapshot={}, bars=[], now=NOW, max_quote_age_seconds=2))

    def test_usable_quote_adds_nothing(self):
        self.assertIsNone(self.call(quote=self.fresh_quote()))

    def test_missing_quote_builds_synthetic_quote_from_last_trade_and_bar_proxy(self):
        out = self.call(quote=None)
        self.assertEqual(out["trigger"], "quote_missing")
        self.assertEqual(out["proxy_source"], "1m_bar_high_low_median")
        self.assertEqual(out["last_trade_price"], "10.08")
        self.assertEqual(Decimal(out["spread_proxy"]), Decimal("0.11"))
        self.assertEqual(Decimal(out["synthetic_bid"]), Decimal("10.025"))
        self.assertEqual(Decimal(out["synthetic_ask"]), Decimal("10.135"))
        self.assertEqual(out["spread_proxy_bars"], 5)
        self.assertTrue(out["synthetic_ask_above_entry_limit"])
        self.assertEqual(out["reasons"], [])
        self.assertIs(out["would_accept"], True)
        self.assertIs(out["accepted"], False)
        self.assertEqual(out["path"], "day_trade")
        self.assertEqual(out["watch_policy"], "market_movers")

    def test_stale_and_zero_quotes_trigger(self):
        self.assertEqual(self.call(quote=self.fresh_quote(age=120))["trigger"], "quote_stale")
        self.assertEqual(self.call(quote=self.fresh_quote(bid="0", ask="0"))["trigger"], "quote_zero")

    def test_stale_last_trade_fails_the_same_freshness_rule(self):
        out = self.call(trade_age=30)
        self.assertEqual(out["reasons"], ["stale_or_invalid_feed"])
        self.assertIs(out["would_accept"], False)

    def test_missing_trade_or_bars_is_reported_not_raised(self):
        self.assertEqual(self.call(trade_age=None)["reasons"], ["fallback_last_trade_missing"])
        self.assertEqual(self.call(trade_price="0")["reasons"], ["fallback_last_trade_missing"])
        self.assertEqual(self.call(n_bars=0)["reasons"], ["fallback_bars_missing"])

    def test_record_never_carries_an_order(self):
        for kwargs in ({}, {"trade_age": 30}, {"trade_age": None}, {"quote": self.fresh_quote(age=120)}):
            out = self.call(**kwargs)
            self.assertIs(out["accepted"], False)
            self.assertIs(out["observe_only"], True)
            self.assertEqual(out["order_path"], "none")
            self.assertIs(out["risk_caps_evaluated"], False)
            for key in FORBIDDEN:
                self.assertNotIn(key, out)


class MoversSessionFallbackTests(unittest.TestCase):
    def run_cycle(self, mode, quote="fresh", trade_age=1, execute=True, rows=None):
        with tempfile.TemporaryDirectory() as directory:
            cfg = config(directory, day_trade_watch_policy="market_movers")
            cfg = replace(cfg, stock_quote_fallback_mode=mode)
            cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            broker = QuoteBroker(quote, trade_age)
            client = PaperClient(cfg, transport=broker.request, clock=lambda: broker.now)
            journal = Journal(cfg.db_path, sample_seconds=0, min_free_bytes=0)
            providers = ProviderSet(gainers_scanner=ListScanner(rows or [srow("ANT", "10.08", "12", rank=1)]))
            engine = PatternEngine(RiskConfig(), providers, data_feed="iex", params=MOVERS)
            session = DayTradeEquitySession(cfg, client, journal, providers=providers, engine=engine,
                                            clock=lambda: broker.now)
            out = session.cycle(execute=execute, session_ledger=LEDGER)
            return out, broker, sorted(engine.candidates), session.take_scan_event()

    def test_stale_quote_logs_observation_and_never_submits(self):
        out, broker, _, _ = self.run_cycle("observe", "stale")
        self.assertEqual(broker.posts, [])
        self.assertEqual(out["orders_submitted"], 0)
        obs, = out["quote_fallback_observations"]
        self.assertEqual((obs["symbol"], obs["trigger"], obs["path"]), ("ANT", "quote_stale", "day_trade"))
        self.assertEqual(obs["real_outcome"], "stale_or_invalid_feed")
        self.assertIs(obs["would_accept"], True)
        self.assertIs(obs["accepted"], False)
        self.assertEqual(obs["order_path"], "none")
        self.assertEqual(obs["pattern"], "bull_flag")
        self.assertEqual(Decimal(obs["spread_proxy"]), Decimal("0.11"))   # cached triggering bar
        for key in FORBIDDEN:
            self.assertNotIn(key, obs)

    def test_missing_quote_logs_observation_and_never_submits(self):
        out, broker, _, _ = self.run_cycle("observe", "missing")
        self.assertEqual(broker.posts, [])
        obs, = out["quote_fallback_observations"]
        self.assertEqual(obs["trigger"], "quote_missing")
        self.assertEqual(obs["real_outcome"], "no_quote_for_entry")
        entry = next(a for a in out["actions"] if a["kind"] == "day_trade_entry")
        self.assertFalse(entry["submitted"])
        self.assertEqual(entry["error_code"], "no_quote_for_entry")

    def test_off_mode_is_silent_and_identical(self):
        for quote in ("stale", "missing", "zero", "fresh"):
            with self.subTest(quote=quote):
                off, off_broker, off_watch, off_scan = self.run_cycle("off", quote)
                obs, obs_broker, obs_watch, obs_scan = self.run_cycle("observe", quote)
                self.assertNotIn("quote_fallback_observations", off)
                self.assertEqual(off_broker.posts, obs_broker.posts)
                self.assertEqual(off["actions"], obs["actions"])
                self.assertEqual(off["decisions"], obs["decisions"])
                # No extra API calls and no change to what is scanned or watched.
                self.assertEqual(off_broker.data_reads, obs_broker.data_reads)
                self.assertEqual(off_broker.snapshot_reads, obs_broker.snapshot_reads)
                self.assertEqual(off_watch, obs_watch)
                self.assertEqual(off_scan, obs_scan)

    def test_fresh_quote_still_submits_exactly_as_before_and_adds_nothing(self):
        out, broker, _, _ = self.run_cycle("observe", "fresh")
        self.assertEqual(len(broker.posts), 1)
        self.assertNotIn("quote_fallback_observations", out)

    def test_zero_quote_is_observed_but_real_path_is_unchanged(self):
        off, off_broker, _, _ = self.run_cycle("off", "zero")
        out, broker, _, _ = self.run_cycle("observe", "zero")
        self.assertEqual(off_broker.posts, broker.posts)
        obs, = out["quote_fallback_observations"]
        self.assertEqual(obs["trigger"], "quote_zero")

    def test_unarmed_session_makes_no_quote_reads_and_no_observation(self):
        out, broker, _, _ = self.run_cycle("observe", "stale", execute=False)
        self.assertEqual(broker.snapshot_reads, 0)
        self.assertNotIn("quote_fallback_observations", out)
        self.assertEqual(broker.posts, [])

    def test_observations_are_bounded_per_cycle(self):
        status = {}
        session = object.__new__(DayTradeEquitySession)
        session.config = _Cfg("observe")
        session.engine = type("E", (), {"series": {}})()
        session._last_raw_snapshot = {"ANT": {"latestTrade": {"p": "10", "t": NOW.isoformat()}}}
        session.clock = lambda: NOW
        session.risk_config = RiskConfig()
        session.watch_policy = "market_movers"
        for _ in range(stock_quote_fallback.MOVERS_MAX_OBSERVATIONS + 3):
            session._observe_quote_fallback(status, {"symbol": "ANT"}, None, bars(1)[0])
        self.assertEqual(len(status["quote_fallback_observations"]), stock_quote_fallback.MOVERS_MAX_OBSERVATIONS)


class FakeLogger:
    run_key = "run-1"

    def __init__(self):
        self.signals, self.orders = [], []

    def log_signal_evaluated(self, **kwargs):
        self.signals.append(kwargs)

    def log_paper_order(self, **kwargs):
        self.orders.append(kwargs)


class HookPayloadTests(unittest.TestCase):
    def test_day_trade_observation_logged_as_observe_only_signal(self):
        out, _, _, _ = MoversSessionFallbackTests().run_cycle("observe", "stale")
        logger = FakeLogger()
        result = {"day_trade": out, "completed_at": NOW.isoformat()}
        paper_run_hooks.record_day_trade_quote_fallback(logger, result, "c1")
        self.assertEqual(logger.orders, [])
        row, = logger.signals
        self.assertEqual(row["event_key"], "quote-fallback:day-trade:run-1:c1:ANT:0")
        self.assertIs(row["accepted"], False)
        self.assertEqual(row["symbol"], "ANT")
        self.assertEqual(row["reasons"], ())
        metrics = row["metrics"]
        self.assertEqual((metrics["observe_only"], metrics["order_path"], metrics["quote_fallback"]),
                         (True, "none", True))
        self.assertEqual((metrics["path"], metrics["watch_policy"], metrics["trigger"]),
                         ("day_trade", "market_movers", "quote_stale"))
        self.assertIs(metrics["would_accept"], True)
        self.assertEqual(metrics["real_outcome"], "stale_or_invalid_feed")
        self.assertEqual(metrics["fallback_mode"], "observe")
        self.assertEqual(metrics["last_trade_price"], "10.08")

    def test_nothing_logged_without_observations(self):
        logger = FakeLogger()
        out, _, _, _ = MoversSessionFallbackTests().run_cycle("off", "stale")
        paper_run_hooks.record_day_trade_quote_fallback(logger, {"day_trade": out}, "c1")
        paper_run_hooks.record_day_trade_quote_fallback(logger, {}, "c1")
        paper_run_hooks.record_day_trade_quote_fallback(
            logger, {"day_trade": {"quote_fallback_observations": [{"observe_only": False}]}}, "c1")
        self.assertEqual((logger.signals, logger.orders), ([], []))


class LiquidMomentumSleeveTests(unittest.TestCase):
    """The V2 sleeve runs through PaperSession, the same hook as the legacy watchlist."""

    def cycle(self, mode, mutate):
        with tempfile.TemporaryDirectory() as directory:
            cfg = momentum_config(directory)
            cfg = replace(cfg, stock_quote_fallback_mode=mode)
            cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            venue = at_now(FakeVenue(cfg))
            snap = venue_snapshot(venue)
            mutate(snap)
            with PaperSession(cfg, venue.client, clock=lambda: venue.now) as session:
                result = session.cycle(snapshots=[snap], session_ledger=venue.ledger(), execute=True)
            return result, [c for c in venue.calls if c["method"] == "POST"]

    def test_zero_quote_observed_on_v2_sleeve_without_orders(self):
        zero = lambda s: s["quote"].update(bid="0", ask="0")
        result, posts = self.cycle("observe", zero)
        decision = result["decisions"][0]
        obs = decision["quote_fallback_observation"]
        self.assertEqual(obs["trigger"], "quote_zero")
        self.assertIs(obs["accepted"], False)
        self.assertEqual(obs["order_path"], "none")
        self.assertEqual(posts, [])
        off, off_posts = self.cycle("off", zero)
        self.assertNotIn("quote_fallback_observation", off["decisions"][0])
        self.assertEqual(off_posts, [])

    def test_fresh_quote_v2_sleeve_unchanged(self):
        result, posts = self.cycle("observe", lambda s: None)
        off, off_posts = self.cycle("off", lambda s: None)
        self.assertNotIn("quote_fallback_observation", result["decisions"][0])
        self.assertEqual(len(posts), len(off_posts))


class HashTests(unittest.TestCase):
    def test_no_new_config_field_prod_shape_hash_depends_only_on_existing_switch(self):
        base = Config.from_env(PROD_SHAPE)
        self.assertEqual(base.review_hash(), Config.from_env({**PROD_SHAPE, "STOCK_QUOTE_FALLBACK_MODE": "off"}).review_hash())
        movers = {**PROD_SHAPE, "DAY_TRADE_WATCH_POLICY": "market_movers", "STOCK_QUOTE_FALLBACK_MODE": "observe"}
        self.assertEqual(Config.from_env(movers).stock_quote_fallback_mode, "observe")


if __name__ == "__main__":
    unittest.main()
