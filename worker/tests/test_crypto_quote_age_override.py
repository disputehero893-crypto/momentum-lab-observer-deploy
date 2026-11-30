"""CRYPTO_MAX_QUOTE_AGE_SECONDS: crypto-only freshness; stocks stay on RiskConfig. Offline."""
from dataclasses import replace
from decimal import Decimal
import tempfile
import unittest

from momentum.config import Config, ConfigError
from momentum.crypto_paper_loop import CryptoPaperLoop
from momentum.paper_risk import CRYPTO_PAPER_FEED, limits_for_risk
from momentum.risk import RiskConfig
from momentum.session import PaperSession
from worker_fakes import armed_config

BASE = {"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true", "ALPACA_API_KEY": "x",
        "ALPACA_SECRET_KEY": "y", "CRYPTO_WATCHLIST": "BTC/USD,ETH/USD,SOL/USD",
        "CRYPTO_PAPER_EXECUTION_ENABLED": "true"}


class CryptoQuoteAgeConfigTests(unittest.TestCase):
    def test_default_is_2s_and_hash_unchanged(self):
        default = Config.from_env(BASE)
        explicit = Config.from_env({**BASE, "CRYPTO_MAX_QUOTE_AGE_SECONDS": "2"})
        self.assertEqual(default.crypto_max_quote_age_seconds, 2.0)
        self.assertEqual(default.review_hash(), explicit.review_hash())

    def test_10s_changes_hash_only_when_crypto_armed(self):
        ten = Config.from_env({**BASE, "CRYPTO_MAX_QUOTE_AGE_SECONDS": "10"})
        self.assertNotEqual(ten.review_hash(), Config.from_env(BASE).review_hash())
        off = {k: v for k, v in BASE.items() if k != "CRYPTO_PAPER_EXECUTION_ENABLED"}
        self.assertEqual(Config.from_env({**off, "CRYPTO_MAX_QUOTE_AGE_SECONDS": "10"}).review_hash(),
                         Config.from_env(off).review_hash())

    def test_bounds(self):
        for bad in ("0", "-1", "31"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Config.from_env({**BASE, "CRYPTO_MAX_QUOTE_AGE_SECONDS": bad})
        self.assertEqual(Config.from_env({**BASE, "CRYPTO_MAX_QUOTE_AGE_SECONDS": "30"}).crypto_max_quote_age_seconds, 30.0)

    def test_quote_max_age_still_capped_at_5(self):
        with self.assertRaises(ConfigError):
            Config.from_env({**BASE, "QUOTE_MAX_AGE_SECONDS": "10"})


class CryptoQuoteAgeScopeTests(unittest.TestCase):
    def test_crypto_loop_uses_10s_and_keeps_every_other_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), crypto_max_quote_age_seconds=10.0,
                          risk_overrides={"per_trade_risk": "20"})
            loop = CryptoPaperLoop.__new__(CryptoPaperLoop)
            loop.config = cfg
            crypto = loop._risk_cfg()
            shared = RiskConfig(**cfg.risk_overrides)
            self.assertEqual(crypto.max_quote_age_seconds, Decimal("10"))
            self.assertEqual(shared.max_quote_age_seconds, Decimal("2"))
            self.assertEqual(replace(crypto, max_quote_age_seconds=shared.max_quote_age_seconds), shared)
            self.assertEqual(limits_for_risk(crypto, feed=CRYPTO_PAPER_FEED).max_feed_age_ms, 10000)

    def test_stock_session_risk_stays_2s(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), crypto_max_quote_age_seconds=10.0)
            session = PaperSession(cfg, provider=None)
            self.assertEqual(session.risk.config.max_quote_age_seconds, Decimal("2"))


if __name__ == "__main__":
    unittest.main()
