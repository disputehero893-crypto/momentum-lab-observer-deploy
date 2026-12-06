"""Reviewed ranked spread limits at discovery and paper order submission."""
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit
import tempfile
import unittest

from momentum.config import Config, ConfigError
from momentum.crypto_discovery import PaperCryptoUniverse
from momentum.crypto_execution import PAPER_HOST, CryptoPaperError
from momentum.crypto_paper_loop import CryptoPaperLoop
from momentum.crypto_paper_strategy import quote_from_row

from test_crypto_paper_autopilot import NOW, PAIR, Transport, ready, rising_watches, watch
from test_dynamic_crypto_universe import asset, snapshot


class RankedSpreadTests(unittest.TestCase):
    def test_configuration_rejects_wider_or_invalid_limits_and_rehashes_tighter_limit(self):
        env = {"MOMENTUM_MODE": "paper", "CRYPTO_PAPER_EXECUTION_ENABLED": "true",
               "CRYPTO_UNIVERSE_MODE": "dynamic"}
        default = Config.from_env(env)
        self.assertEqual(default.review_hash(),
                         Config.from_env({**env, "CRYPTO_ENTRY_MAX_SPREAD_BPS": "25"}).review_hash())
        tight = Config.from_env({**env, "CRYPTO_ENTRY_MAX_SPREAD_BPS": "10"})
        self.assertNotEqual(default.review_hash(), tight.review_hash())
        self.assertEqual(tight.review_hash(),
                         Config.from_env({**env, "CRYPTO_ENTRY_MAX_SPREAD_BPS": "10.0"}).review_hash())
        for invalid in ("0", "-1", "25.01", "NaN", "Infinity", "10 bps"):
            with self.subTest(invalid=invalid), self.assertRaises(ConfigError):
                Config.from_env({**env, "CRYPTO_ENTRY_MAX_SPREAD_BPS": invalid})

    def test_tighter_limit_ranks_only_narrow_pairs_without_hiding_quote_coverage(self):
        cfg = Config.from_env({
            "MOMENTUM_MODE": "paper", "ALPACA_API_KEY": "fake-key", "ALPACA_SECRET_KEY": "fake-secret",
            "CRYPTO_UNIVERSE_MODE": "dynamic", "CRYPTO_ENTRY_MAX_SPREAD_BPS": "10",
        })

        def catalog(method, url, _headers, payload):
            self.assertEqual((method, urlsplit(url).hostname, payload), ("GET", PAPER_HOST, None))
            return [asset("DOGE/USD"), asset("SHIB/USD")]

        class Reader:
            def snapshots(self, pairs):
                return {pair: snapshot(NOW, ask="0.10015" if pair == "SHIB/USD" else "0.10005")
                        for pair in pairs}

        universe = PaperCryptoUniverse(cfg, clock=lambda: NOW, transport=catalog)
        universe.refresh_ranking(Reader())
        self.assertEqual(universe.entry_pairs(), ("DOGE/USD",))
        self.assertEqual(universe.pairs(), ("DOGE/USD", "SHIB/USD"))
        self.assertEqual(universe.rank_status["rejects"], {"spread_too_wide": 1})

    def test_ranked_buy_rechecks_spread_and_protective_sell_ignores_entry_spread(self):
        class CatalogReader:
            def snapshots(self, pairs):
                return {pair: snapshot(NOW) for pair in pairs}

        class PaperTransport(Transport):
            def __call__(self, method, url, headers, payload):
                if method == "GET" and urlsplit(url).path == "/v2/account":
                    return {"equity": "10000", "buying_power": "10000"}
                return super().__call__(method, url, headers, payload)

        def catalog(method, url, _headers, payload):
            self.assertEqual((method, urlsplit(url).hostname, payload), ("GET", PAPER_HOST, None))
            return [{**asset(PAIR), "min_order_size": "0.001", "min_trade_increment": "0.0001",
                     "price_increment": "0.01"}]

        for cap, widened_ask in ((None, "101.08"), (Decimal("10"), "100.96")):
            with self.subTest(cap=cap), tempfile.TemporaryDirectory() as directory:
                now = NOW
                cfg = ready(directory, crypto_universe_mode="dynamic", crypto_entry_max_spread_bps=cap)
                universe = PaperCryptoUniverse(cfg, clock=lambda: now, transport=catalog)
                universe.refresh_ranking(CatalogReader())
                self.assertEqual(universe.entry_pairs(), (PAIR,))
                broker = PaperTransport()
                loop = CryptoPaperLoop(cfg, clock=lambda: now, transport=broker, universe=universe)
                for report in rising_watches()[:3]:
                    loop.cycle(report)
                wide = loop.cycle(watch(now, "100.80", widened_ask))
                self.assertEqual(wide["orders_submitted"], 0)
                self.assertIn("spread_too_wide", [row["reason"] for row in wide["decisions"]])
                self.assertEqual(broker.calls, [])

                now += timedelta(milliseconds=100)
                narrow = loop.cycle(watch(now, "101.02", "101.07", age_ms=100))
                self.assertEqual(narrow["orders_submitted"], 1)
                self.assertEqual(broker.calls[-1]["payload"]["side"], "buy")
                now += timedelta(milliseconds=100)
                stop = loop.cycle(watch(now, "98.90", "100.03", age_ms=100))
                self.assertEqual(stop["orders_submitted"], 1)
                self.assertEqual(broker.calls[-1]["payload"]["side"], "sell")

    def test_ranked_buy_rechecks_the_rounded_limit_against_the_bid(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = ready(directory, crypto_universe_mode="dynamic",
                        crypto_entry_max_spread_bps=Decimal("10"))
            venue_asset = {**asset(PAIR), "min_order_size": "0.001", "price_increment": "0.10"}
            universe = PaperCryptoUniverse(cfg, clock=lambda: NOW, transport=lambda *_: [venue_asset])
            loop = CryptoPaperLoop(cfg, clock=lambda: NOW, transport=Transport(), universe=universe)
            quote = quote_from_row(watch(NOW, "99.98", "100.04")["rows"][0], now=NOW)
            order = {"qty": "1", "limit_price": "100.04", "time_in_force": "ioc"}
            with self.assertRaisesRegex(CryptoPaperError, "spread_too_wide"):
                loop._entry_order(order, quote, loop._risk_cfg())
