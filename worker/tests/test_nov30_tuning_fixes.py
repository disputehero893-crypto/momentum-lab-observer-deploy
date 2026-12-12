"""Nov 30 paper-tuning: crypto min rise, stock last-trade age, scanner picks. Offline."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest

from momentum.config import DEFAULT_STOCK_MAX_TRADE_AGE_SECONDS, Config, ConfigError
from momentum.crypto_paper_strategy import MIN_RISE, decide_crypto, min_rise_from_config
from momentum.day_trade_session import scanner_picks_payload
from momentum.paper_run_hooks import record_cycle
from momentum.paper_run_logging import EVENT_KINDS
from momentum.risk import RiskConfig
from momentum.strategy import evaluate_setup
from tests.test_day_trade_profiles import HOSTED_SHAPE_ENV, HOSTED_SHAPE_HASH
from tests.test_strategy import experimental, valid_snapshot


CRYPTO_BASE = {
    "MOMENTUM_MODE": "paper",
    "PAPER_TRADING_ENABLED": "true",
    "ALPACA_API_KEY": "x",
    "ALPACA_SECRET_KEY": "y",
    "CRYPTO_WATCHLIST": "BTC/USD,ETH/USD,SOL/USD",
    "CRYPTO_PAPER_EXECUTION_ENABLED": "true",
}

# Hosted paper shape, with dummy keys.
PROD_SHAPE = {
    "MOMENTUM_MODE": "paper",
    "PAPER_TRADING_ENABLED": "true",
    "ALPACA_API_KEY": "dummy-key",
    "ALPACA_SECRET_KEY": "dummy-secret",
    "ALPACA_DATA_FEED": "iex",
    "WATCHLIST": "AAPL,MSFT,SPY",
    "CRYPTO_PAPER_EXECUTION_ENABLED": "true",
    "CRYPTO_WATCHLIST": "BTC/USD,ETH/USD,SOL/USD",
    "ACCOUNTING_COST_POLICY": "actual",
    "ACCOUNTING_HISTORY_START": "2026-10-21T00:00:00Z",
    "ACCOUNTING_BASELINE_AUTO": "true",
    "DAY_TRADE_PROFILE": "small_cap_candle_patterns_iex_v1",
    "AI_ADVISOR_MODE": "advise",
    "OANDA_PRACTICE_ORDERS_ENABLED": "false",
    "CRYPTO_MAX_QUOTE_AGE_SECONDS": "10",
}
# Includes the 30 s IEX last-trade default (00b33bf8... with the old inherited 2 s).
PROD_SHAPE_HASH = "5d7596261071a575720b625d69121d0e10920a7e5e5d437c07c91e624457bb36"


def _quote(mid="100", age_ms=100):
    mid = Decimal(mid)
    return {
        "pair": "SOL/USD",
        "bid": mid - Decimal("0.01"),
        "ask": mid + Decimal("0.01"),
        "mid": mid,
        "source_at": datetime(2026, 11, 30, 20, 0, tzinfo=timezone.utc),
        "age_ms": age_ms,
    }


def _decide(history, mid="100.20", min_rise=None):
    return decide_crypto(
        _quote(mid), [Decimal(str(value)) for value in history], None,
        risk_cfg=RiskConfig(), exposure=Decimal("0"), open_positions=0,
        realized_pnl=Decimal("0"), min_rise=min_rise,
    )


class CryptoMomentumRiseTests(unittest.TestCase):
    def test_default_is_half_percent_and_hash_unchanged(self):
        default = Config.from_env(CRYPTO_BASE)
        explicit = Config.from_env({**CRYPTO_BASE, "CRYPTO_MOMENTUM_MIN_RISE_PCT": "0.5"})
        self.assertEqual(default.crypto_momentum_min_rise_pct, 0.5)
        self.assertEqual(min_rise_from_config(default), MIN_RISE)
        self.assertEqual(default.review_hash(), explicit.review_hash())
        self.assertEqual(default.review_hash(), Config.from_env(CRYPTO_BASE).review_hash())

    def test_0_20_changes_hash_only_when_crypto_armed(self):
        proposed = Config.from_env({**CRYPTO_BASE, "CRYPTO_MOMENTUM_MIN_RISE_PCT": "0.20"})
        self.assertEqual(proposed.crypto_momentum_min_rise_pct, 0.20)
        self.assertEqual(min_rise_from_config(proposed), Decimal("0.002"))
        self.assertNotEqual(proposed.review_hash(), Config.from_env(CRYPTO_BASE).review_hash())
        off = {k: v for k, v in CRYPTO_BASE.items() if k != "CRYPTO_PAPER_EXECUTION_ENABLED"}
        self.assertEqual(
            Config.from_env({**off, "CRYPTO_MOMENTUM_MIN_RISE_PCT": "0.20"}).review_hash(),
            Config.from_env(off).review_hash(),
        )

    def test_bounds(self):
        for bad in ("0", "-0.1", "2.1", "50"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Config.from_env({**CRYPTO_BASE, "CRYPTO_MOMENTUM_MIN_RISE_PCT": bad})
        self.assertEqual(
            Config.from_env({**CRYPTO_BASE, "CRYPTO_MOMENTUM_MIN_RISE_PCT": "2"}).crypto_momentum_min_rise_pct,
            2.0,
        )

    def test_0_20_rise_buys_and_default_bar_still_holds(self):
        # Monotonic 0.20% rise: 100.00 -> 100.20 over four points.
        history = ("100.00", "100.07", "100.14")
        at_020 = _decide(history, "100.20", min_rise=Decimal("0.002"))
        self.assertEqual(at_020["action"], "buy", at_020)
        self.assertEqual(at_020["reason"], "momentum_rise")
        at_default = _decide(history, "100.20")
        self.assertEqual(at_default["action"], "hold")
        self.assertEqual(at_default["reason"], "momentum_not_rising")
        # The original 0.50% bar still buys when the rise is large enough.
        strong = _decide(("100.00", "100.20", "100.40"), "100.50")
        self.assertEqual(strong["action"], "buy")


class StockTradeAgeTests(unittest.TestCase):
    def test_unset_defaults_to_30s_for_sparse_iex_prints(self):
        unset = Config.from_env(CRYPTO_BASE)
        self.assertEqual(unset.stock_max_trade_age_seconds, 30.0)
        self.assertEqual(unset.stock_max_trade_age_seconds, DEFAULT_STOCK_MAX_TRADE_AGE_SECONDS)
        self.assertEqual(Config().stock_max_trade_age_seconds, 30.0)
        blank = Config.from_env({**CRYPTO_BASE, "STOCK_MAX_TRADE_AGE_SECONDS": "  "})
        self.assertEqual(blank.stock_max_trade_age_seconds, 30.0)
        self.assertEqual(blank.review_hash(), unset.review_hash())
        self.assertEqual(unset.public()["stock_max_trade_age_seconds"], 30.0)

    def test_explicit_default_hashes_the_same_as_unset(self):
        unset = Config.from_env(PROD_SHAPE)
        for raw in ("30", "30.0", "30.00"):
            with self.subTest(raw=raw):
                explicit = Config.from_env({**PROD_SHAPE, "STOCK_MAX_TRADE_AGE_SECONDS": raw})
                self.assertEqual(explicit.review_hash(), unset.review_hash())

    def test_effective_cutoff_is_always_in_the_review_hash(self):
        values = {Config.from_env({**PROD_SHAPE, "STOCK_MAX_TRADE_AGE_SECONDS": raw}).review_hash()
                  for raw in ("2", "15", "30", "45", "60")}
        self.assertEqual(len(values), 5)

    def test_iex_gap_inside_default_is_not_stale_but_past_it_is(self):
        cfg = Config.from_env(CRYPTO_BASE)
        snapshot = valid_snapshot()
        now = datetime.fromisoformat(snapshot["now"].replace("Z", "+00:00"))
        for age, stale in ((5, False), (15, False), (29, False), (31, True), (45, True)):
            with self.subTest(age=age):
                snap = valid_snapshot()
                snap["last_trade"]["timestamp"] = snap["last_trade"]["received_at"] = (
                    now - timedelta(seconds=age)).isoformat()
                result = evaluate_setup(snap, experimental(),
                                        max_trade_age_seconds=cfg.stock_max_trade_age_seconds)
                self.assertEqual(result.reasons == ("stale_trade",), stale, result.reasons)

    def test_strategy_level_none_still_inherits_quote_age(self):
        # Direct evaluate_setup callers (research/replay) keep the 2 s fallback;
        # the paper session always passes the config value.
        snapshot = valid_snapshot()
        now = datetime.fromisoformat(snapshot["now"].replace("Z", "+00:00"))
        snapshot["last_trade"]["timestamp"] = snapshot["last_trade"]["received_at"] = (
            now - timedelta(seconds=5)
        ).isoformat()
        self.assertEqual(evaluate_setup(snapshot, experimental()).reasons, ("stale_trade",))
        allowed = evaluate_setup(snapshot, experimental(), max_trade_age_seconds=15)
        self.assertNotEqual(allowed.reasons, ("stale_trade",))

    def test_explicit_15s_changes_hash(self):
        fifteen = Config.from_env({**CRYPTO_BASE, "STOCK_MAX_TRADE_AGE_SECONDS": "15"})
        self.assertEqual(fifteen.stock_max_trade_age_seconds, 15.0)
        self.assertNotEqual(fifteen.review_hash(), Config.from_env(CRYPTO_BASE).review_hash())
        # Still hashed when crypto paper is off — this is a stock setting.
        off = {k: v for k, v in CRYPTO_BASE.items() if k != "CRYPTO_PAPER_EXECUTION_ENABLED"}
        self.assertNotEqual(
            Config.from_env({**off, "STOCK_MAX_TRADE_AGE_SECONDS": "15"}).review_hash(),
            Config.from_env(off).review_hash(),
        )

    def test_bounds(self):
        for bad in ("0", "-1", "61", "nan", "inf"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Config.from_env({**CRYPTO_BASE, "STOCK_MAX_TRADE_AGE_SECONDS": bad})
        self.assertEqual(
            Config.from_env({**CRYPTO_BASE, "STOCK_MAX_TRADE_AGE_SECONDS": "60"}).stock_max_trade_age_seconds,
            60.0,
        )

    def test_quote_age_stays_2s_when_trade_age_is_looser(self):
        snapshot = valid_snapshot()
        now = datetime.fromisoformat(snapshot["now"].replace("Z", "+00:00"))
        stale_quote = (now - timedelta(seconds=5)).isoformat()
        snapshot["quote"]["timestamp"] = snapshot["quote"]["received_at"] = stale_quote
        result = evaluate_setup(snapshot, experimental(), max_trade_age_seconds=15)
        self.assertEqual(result.reasons, ("stale_quote",))


class ScannerPicksTests(unittest.TestCase):
    def test_event_kind_is_registered(self):
        self.assertIn("scanner_picks", EVENT_KINDS)

    def test_payload_keeps_tickers_scores_reasons_and_drops_headlines(self):
        scanned_at = datetime(2026, 11, 30, 14, 45, tzinfo=timezone.utc)
        payload = scanner_picks_payload(
            {
                "ABCD": {
                    "passed": True, "reasons": [], "rank": 1,
                    "iex_pace_rvol": Decimal("4.2"), "float_shares": 5_000_000,
                    "fresh_catalyst": False,
                    "catalyst": {"headline": "SHOULD_NOT_APPEAR", "source": "news"},
                },
                "EFGH": {"passed": False, "reasons": ["iex_pace_rvol_below_3x", "float_unknown"], "rank": 2},
            },
            scanned_at=scanned_at,
            profile="small_cap_candle_patterns_iex_v1",
        )
        self.assertEqual(payload["candidates"], ["ABCD"])
        self.assertEqual(payload["scanned_symbols"], 2)
        self.assertEqual(payload["scanned_at"], scanned_at.isoformat())
        self.assertEqual(payload["picks"][0]["symbol"], "ABCD")
        self.assertEqual(payload["picks"][0]["rank"], 1)
        self.assertEqual(payload["picks"][0]["iex_pace_rvol"], "4.2")
        self.assertNotIn("catalyst", payload["picks"][0])
        self.assertNotIn("headline", payload["picks"][0])
        blob = str(payload)
        self.assertNotIn("SHOULD_NOT_APPEAR", blob)
        self.assertEqual(payload["picks"][1]["reasons"], ["iex_pace_rvol_below_3x", "float_unknown"])

    def test_hooks_write_one_event_and_status_stays_symbol_free(self):
        from tests.test_day_trade_session import DayTradeSessionTests

        class Capture(DayTradeSessionTests):
            def runTest(self):
                pass

        fixture = Capture()
        fixture.setUp()
        try:
            session = fixture.session()
            out = session.cycle(execute=True, session_ledger={"complete": True, "realized_pnl": "0",
                                                              "fees": "0", "environment": "paper"})
            event = session.take_scan_event()
            self.assertIsNotNone(event)
            self.assertIn("ABCD", event["candidates"])
            self.assertEqual(event["picks"][0]["symbol"], "ABCD")
            # Cycle result and /health scan_summary must not include the picks payload.
            self.assertNotIn("scan_event", out)
            self.assertNotIn("picks", out)
            health_scan = session.scan_summary()
            self.assertNotIn("picks", health_scan)
            self.assertNotIn("ABCD", str(health_scan))
            self.assertIsNone(session.take_scan_event())  # one-shot

            rows = []

            class Logger:
                enabled = True
                run_id = "run-1"
                run_key = "paper-2026-11-30:test"

                def log_scanner_picks(self, *, payload, event_key=None, occurred_at=None):
                    rows.append((payload, event_key, occurred_at))
                    return True

                def log_heartbeat(self, **kwargs):
                    return True

                def log_blocker(self, *args, **kwargs):
                    return True

                def log_signal_evaluated(self, **kwargs):
                    return True

                def log_paper_order(self, **kwargs):
                    return True

            # Re-run so a fresh event is pending, then record_cycle consumes it.
            fixture.broker.now = fixture.broker.now  # same window, but last_scan blocks a new pass
            # Force another scan by clearing the interval.
            session._last_scan = None
            session.cycle(execute=False, session_ledger={"complete": True, "realized_pnl": "0",
                                                         "fees": "0", "environment": "paper"})
            worker = SimpleNamespace(day_trade=session, paper_run_logger=Logger(), _paper_feed_state=None)
            record_cycle(worker, {"cycle_id": "c1", "completed_at": event["scanned_at"],
                                  "session": {}, "blockers": []})
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0]["candidates"], ["ABCD"])
            self.assertTrue(rows[0][1].startswith("scanner-picks:"))
            self.assertIsNone(session.take_scan_event())
        finally:
            fixture.tearDown()


class HashStabilityTests(unittest.TestCase):
    def test_current_paper_defaults_match_the_expected_review_hashes(self):
        self.assertEqual(Config.from_env(HOSTED_SHAPE_ENV).review_hash(), HOSTED_SHAPE_HASH)
        current = Config.from_env(PROD_SHAPE)
        self.assertEqual(current.review_hash(), PROD_SHAPE_HASH)
        # Setting a knob to its default keeps the same paper review hash.
        same = Config.from_env({**PROD_SHAPE, "CRYPTO_MOMENTUM_MIN_RISE_PCT": "0.5"})
        self.assertEqual(same.review_hash(), current.review_hash())

    def test_reviewed_round_four_hashes_for_the_proposed_paper_settings(self):
        proposed = {
            **PROD_SHAPE,
            "CRYPTO_MAX_QUOTE_AGE_SECONDS": "15",
            "CRYPTO_MOMENTUM_MIN_RISE_PCT": "0.20",
            "STOCK_MAX_TRADE_AGE_SECONDS": "15",
        }
        self.assertEqual(Config.from_env(proposed).review_hash(),
                         "5571c0f2c18a74a2be799568a4cbb3d9ed6e6c8c33469353a1a24e0eb88ab2e1")
        self.assertEqual(Config.from_env({**proposed, "CRYPTO_UNIVERSE_MODE": "dynamic"}).review_hash(),
                         "f7c5bbeaa7ac674734db769ab51cc3eb6b09c778c5586f8593fb7324f655670f")


if __name__ == "__main__":
    unittest.main()
