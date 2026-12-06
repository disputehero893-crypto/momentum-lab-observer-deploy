from dataclasses import replace
import tempfile
import unittest

from momentum.config import Config, ConfigError
from momentum.alpaca import PaperClient, PaperDisabled
from worker_fakes import armed_config


class ConfigTests(unittest.TestCase):
    def test_demo_default_never_calls_transport(self):
        calls = []
        cfg = Config.from_env({})
        self.assertEqual(cfg.mode, "demo")
        self.assertFalse(cfg.paper_enabled)
        client = PaperClient(cfg, transport=lambda *args: calls.append(args))
        with self.assertRaises(PaperDisabled):
            client.account()
        self.assertEqual(calls, [])

    def test_live_mode_host_and_wildcard_rejected(self):
        for env in ({"MOMENTUM_MODE": "live"}, {"APCA_API_BASE_URL": "https://api.alpaca.markets"},
                    {"ALPACA_PAPER_TRADE": "false"}, {"CORS_ORIGIN": "*"},
                    {"STRATEGY_CONFIG_JSON": '{"mode":"live"}'},
                    {"RISK_CONFIG_JSON": '{"unknown_budget":12}'}):
            with self.subTest(env=env), self.assertRaises(ConfigError):
                Config.from_env(env)

    def test_exact_reviewed_configuration_required_and_secrets_redacted(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = armed_config(directory)
            self.assertEqual(cfg.paper_blockers(), [])
            changed = replace(cfg, risk_overrides={"per_trade_risk": "20"})
            self.assertIn("exact_paper_configuration_not_reviewed", changed.paper_blockers())
            self.assertNotIn("FAKE-SECRET", repr(cfg))
            self.assertNotIn("FAKE-KEY", str(cfg.public()))

    def test_exploration_uses_broker_universe_without_stock_watchlist_coupling(self):
        cfg = Config.from_env({"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true",
            "PAPER_EXPLORATION_ENABLED": "true", "ALPACA_API_KEY": "FAKE-KEY",
            "ALPACA_SECRET_KEY": "FAKE-SECRET", "CRYPTO_PAPER_EXECUTION_ENABLED": "true"})
        cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
        self.assertEqual(cfg.paper_blockers(), [])
        many = replace(cfg, crypto_watchlist=tuple(f"COIN{i}/USD" for i in range(24)))
        self.assertEqual(many.review_hash(), cfg.review_hash())
        self.assertEqual(many.paper_blockers(), [])
        self.assertFalse(cfg.public()["live_execution_supported"])

    def test_exploration_allocation_changes_hash_and_live_locks_remain(self):
        cfg = Config.from_env({"PAPER_EXPLORATION_ENABLED": "true"})
        self.assertNotEqual(cfg.review_hash(), replace(cfg, paper_order_equity_fraction=0.1).review_hash())
        self.assertNotEqual(cfg.review_hash(), Config.from_env({}).review_hash())
        for override in ({"MOMENTUM_MODE": "live"}, {"ALPACA_PAPER_TRADE": "false"},
                         {"ALPACA_BASE_URL": "https://api.alpaca.markets"},
                         {"OANDA_ENVIRONMENT": "live"}, {"PAPER_ORDER_EQUITY_FRACTION": "nan"}):
            with self.subTest(override=override), self.assertRaises(ConfigError):
                Config.from_env({"PAPER_EXPLORATION_ENABLED": "true", **override})

