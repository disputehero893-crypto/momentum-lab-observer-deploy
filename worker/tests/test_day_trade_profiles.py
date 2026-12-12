"""Day-trade profiles are opt-in and the paper review hash binds the selected configuration."""
from datetime import datetime, timezone
import unittest

from momentum import day_trade_profiles as dtp
from momentum.config import Config, ConfigError
from momentum.presets import APPROVED_PAPER_PROFILES
from momentum.risk import RiskConfig, RiskManager
from momentum.strategy import load_strategy

# Golden hashes for the current stock risk profile. These include the 30 s
# IEX STOCK_MAX_TRADE_AGE_SECONDS default (before it: 2fd92ffe..., aaa59bec...,
# eae5fdec..., EMPTY_ENV 967ee2aa... with the inherited 2 s last-trade limit).
DEFAULT_HASH = "5c51aaa307447c689e4588e106e39697c28915b901e3495ef72a7b89894d9d50"
EMPTY_ENV_HASH = "f5a3a4614ca31ee5a93d1fdb08aee9c22c1bf424cf8085185413724ed3dbbf1f"
# Same shape as the reviewed hosted worker (stock watchlist + armed crypto paper), no secrets.
HOSTED_SHAPE_ENV = {"MOMENTUM_MODE": "paper", "WATCHLIST": "AAPL,MSFT,SPY",
                    "CRYPTO_WATCHLIST": "BTC/USD,ETH/USD,SOL/USD", "CRYPTO_PAPER_EXECUTION_ENABLED": "true"}
HOSTED_SHAPE_HASH = "d609e84f4d6eddc9cba7e6693f4e4150da8b265d4c9f5430bf1624ad259dc130"
# The same hosted shape with DAY_TRADE_PROFILE=small_cap_candle_patterns_iex_v1.
CANDLE_IEX_HOSTED_SHAPE_HASH = "75f6502306cb570111c53220ad516c4b0790ee2f323c6b9aba9c60c203e4c28d"


class OffByDefaultTests(unittest.TestCase):
    def test_profiles_off_by_default(self):
        self.assertEqual(dtp.DEFAULT_PROFILE, "")
        self.assertEqual(Config().day_trade_profile, "")
        self.assertEqual(Config.from_env({}).day_trade_profile, "")
        self.assertFalse(dtp.RUNTIME_WIRED)
        self.assertEqual(load_strategy().preset, "liquid_large_cap_iex_v2")

    def test_profile_off_aliases_share_the_default_review_hash(self):
        self.assertEqual(Config().review_hash(), DEFAULT_HASH)
        self.assertEqual(Config.from_env({}).review_hash(), EMPTY_ENV_HASH)
        self.assertEqual(Config.from_env(HOSTED_SHAPE_ENV).review_hash(), HOSTED_SHAPE_HASH)
        for off in ("", "off", "none", " OFF "):
            self.assertEqual(Config.from_env({**HOSTED_SHAPE_ENV, "DAY_TRADE_PROFILE": off}).review_hash(),
                             HOSTED_SHAPE_HASH)

    def test_default_adds_no_blockers(self):
        cfg = Config.from_env(HOSTED_SHAPE_ENV)
        self.assertFalse([b for b in cfg.paper_blockers() if "day_trade" in b or "provider" in b])
        report = cfg.public()["day_trade_profile"]
        self.assertEqual(report["selected"], None)
        self.assertFalse(report["active"])
        self.assertEqual(report["available"], ["large_cap_day_trade_v1", "ross_cameron_small_cap_v1",
                                               "small_cap_candle_patterns_iex_v1"])

    def test_invalid_profile_rejected(self):
        with self.assertRaises(ConfigError):
            Config.from_env({"DAY_TRADE_PROFILE": "yolo"})
        with self.assertRaises(ConfigError):
            Config(day_trade_profile="Large_Cap_Day_Trade_V1")

    def test_risk_manager_refuses_profile_intents_until_approved(self):
        # Even if something handed it an intent, the unchanged RiskManager rejects the new profile ids.
        self.assertNotIn("large_cap_day_trade_v1", APPROVED_PAPER_PROFILES)
        self.assertNotIn("ross_cameron_small_cap_v1", APPROVED_PAPER_PROFILES)
        # The candle profile is approved, but only its own day-trade session can submit it.
        self.assertIn("small_cap_candle_patterns_iex_v1", APPROVED_PAPER_PROFILES)
        now = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
        account = {"session_date": "2026-11-23", "equity": "100000", "buying_power": "100000",
                   "realized_pnl": "0", "unrealized_pnl": "0", "fees": "0", "position_qty": 0,
                   "open_order_qty": 0, "as_of": now.isoformat()}
        quote = {"symbol": "SPY", "bid": "100.92", "ask": "100.93", "feed": "iex", "timestamp": now.isoformat(),
                 "received_at": now.isoformat(),
                 "bid_size": 100, "ask_size": 100}
        intent = {"symbol": "SPY", "side": "buy", "mode": "paper", "profile": "large_cap_day_trade_v1",
                  "entry_limit": "100.93", "stop_price": "100.60", "target_price": "101.59", "feed": "iex",
                  "observed_at": now.isoformat(), "liquidity_volume": 1000}
        decision = RiskManager(RiskConfig()).assess(intent, account, quote, now, connected=True, reconciled=True,
                                                    kill_switch=False, halt_new_entries=False)
        self.assertFalse(decision.accepted)
        self.assertIn("unapproved_intent_mode_or_profile", decision.reasons)


class SelectedProfileTests(unittest.TestCase):
    def test_selecting_large_cap_changes_hash_and_blocks_until_wired(self):
        cfg = Config.from_env({**HOSTED_SHAPE_ENV, "DAY_TRADE_PROFILE": "large_cap_day_trade_v1"})
        self.assertNotEqual(cfg.review_hash(), HOSTED_SHAPE_HASH)
        self.assertIn("day_trade_profile_runtime_not_wired", cfg.paper_blockers())
        block = dtp.hash_settings("large_cap_day_trade_v1", {}, "iex")
        self.assertEqual(block["entry_extended_hours"], False)
        self.assertEqual(block["effective_caps"]["per_campaign_risk"], "25.00000")
        self.assertEqual(block["effective_caps"]["symbol_notional"], "1000")
        self.assertEqual(block["universe"], ["AAPL", "MSFT", "SPY"])
        report = cfg.public()["day_trade_profile"]
        self.assertEqual(report["selected"], "large_cap_day_trade_v1")
        self.assertFalse(report["active"])

    def test_large_cap_watchlist_and_feed_rules(self):
        self.assertIn("large_cap_v1_watchlist_must_be_aapl_msft_spy",
                      dtp.blockers("large_cap_day_trade_v1", watchlist=("AAPL", "TSLA"), data_feed="iex"))
        self.assertIn("large_cap_v1_needs_spy_for_aapl_msft",
                      dtp.blockers("large_cap_day_trade_v1", watchlist=("AAPL",), data_feed="iex"))
        self.assertIn("large_cap_v1_reviewed_on_iex_only",
                      dtp.blockers("large_cap_day_trade_v1", watchlist=("SPY",), data_feed="sip"))
        self.assertEqual(dtp.blockers("", watchlist=("SPY",)), [])

    def test_selecting_ross_reports_every_missing_data_source(self):
        cfg = Config.from_env({**HOSTED_SHAPE_ENV, "DAY_TRADE_PROFILE": "ross_cameron_small_cap_v1"})
        blockers = cfg.paper_blockers()
        for reason in ("day_trade_profile_runtime_not_wired", "float_provider_missing", "catalyst_provider_missing",
                       "gainers_scanner_missing", "requires_sip_or_full_tape_feed"):
            self.assertIn(reason, blockers)
        self.assertNotEqual(cfg.review_hash(), HOSTED_SHAPE_HASH)
        self.assertIn("float_provider_missing", cfg.public()["day_trade_profile"]["blockers"])

    def test_selecting_candle_iex_profile_allows_iex_and_needs_float_and_scanner(self):
        cfg = Config.from_env({**HOSTED_SHAPE_ENV, "DAY_TRADE_PROFILE": "small_cap_candle_patterns_iex_v1"})
        self.assertEqual(cfg.data_feed, "iex")
        # Wired: missing providers block only the day-trade session, never the
        # account-wide paper_blockers() that also gate large-cap and crypto orders.
        blockers = cfg.paper_blockers()
        for reason in ("day_trade_profile_runtime_not_wired", "float_provider_missing", "gainers_scanner_missing",
                       "catalyst_provider_missing", "requires_sip_or_full_tape_feed", "data_feed_must_be_iex_or_sip"):
            self.assertNotIn(reason, blockers)
        session_blockers = dtp.blockers("small_cap_candle_patterns_iex_v1", data_feed="iex")
        self.assertEqual(session_blockers, ["float_provider_missing", "gainers_scanner_missing"])
        report = cfg.public()["day_trade_profile"]
        self.assertFalse(report["active"])
        self.assertIn("float_provider_missing", report["blockers"])
        self.assertEqual(cfg.review_hash(), CANDLE_IEX_HOSTED_SHAPE_HASH)
        block = dtp.hash_settings("small_cap_candle_patterns_iex_v1", {}, "iex")
        self.assertEqual((block["universe"], block["feed"]), (["alpaca_movers_scanner"], "iex"))

    def test_profiles_hash_differently_and_follow_risk_config(self):
        large = Config.from_env({**HOSTED_SHAPE_ENV, "DAY_TRADE_PROFILE": "large_cap_day_trade_v1"}).review_hash()
        ross = Config.from_env({**HOSTED_SHAPE_ENV, "DAY_TRADE_PROFILE": "ross_cameron_small_cap_v1"}).review_hash()
        self.assertNotEqual(large, ross)
        a = dtp.hash_settings("large_cap_day_trade_v1", {}, "iex")
        b = dtp.hash_settings("large_cap_day_trade_v1", {"per_trade_risk": "10"}, "iex")
        self.assertNotEqual(a["risk_config_id"], b["risk_config_id"])
        self.assertEqual(b["effective_caps"]["per_campaign_risk"], "10")
        with self.assertRaises(ValueError):
            dtp.hash_settings("", {}, "iex")
        self.assertEqual(dtp.hash_settings("ross_cameron_small_cap_v1", {}, "sip")["universe"], ["full_market_scanner"])


if __name__ == "__main__":
    unittest.main()
