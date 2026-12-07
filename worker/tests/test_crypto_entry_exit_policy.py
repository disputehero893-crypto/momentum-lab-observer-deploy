"""PAPER-ONLY crypto entry/exit policy: no stacking, spacing, per-symbol cap,
stop cooldown, 2% stop / 4% target, risk-based sizing and a configurable max hold."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import tempfile
import unittest

from momentum.config import Config, ConfigError
from momentum.crypto_paper_loop import CryptoPaperLoop, RUN_ID
from momentum.crypto_paper_strategy import exit_policy_from_config, protection_decision
from momentum.journal import Journal
from test_crypto_paper_autopilot import NOW, PAIR, ready, rising_watches, watch
from test_paper_practice_mode import AccountTransport, buys

D = Decimal
POLICY_ENV = {
    "CRYPTO_STACKED_ENTRIES_ENABLED": "false", "CRYPTO_MIN_ENTRY_SPACING_MINUTES": "15",
    "CRYPTO_MAX_SYMBOL_NOTIONAL_USD": "1000", "CRYPTO_STOP_COOLDOWN_MINUTES": "30",
    "CRYPTO_STOP_PCT": "0.02", "CRYPTO_TARGET_PCT": "0.04", "CRYPTO_RISK_PER_TRADE_USD": "12.5",
    "CRYPTO_MAX_HOLD_MINUTES": "240",
}


def policy_config(directory, **changes):
    base = dict(paper_practice_mode="continuous", crypto_stop_pct=D("0.02"), crypto_target_pct=D("0.04"),
                crypto_risk_per_trade_usd=D("12.5"), crypto_max_hold_minutes=240,
                crypto_max_symbol_notional_usd=D("1000"), crypto_min_entry_spacing_minutes=15,
                crypto_stop_cooldown_minutes=30)
    base.update(changes)
    return ready(directory, **base)


def held(entry="100", qty="5", opened=None):
    entry = D(entry)
    return {"qty": D(qty), "entry": entry, "cost_basis_usd": D(qty) * entry,
            "opened_at": (opened or NOW).isoformat()}


def quote(bid, now=NOW):
    bid = D(bid)
    return {"pair": PAIR, "bid": bid, "ask": bid + D("0.02"), "mid": bid + D("0.01"),
            "source_at": now, "age_ms": 0}


class ConfigTests(unittest.TestCase):
    def env(self, **extra):
        return {"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true", "ALPACA_API_KEY": "k",
                "ALPACA_SECRET_KEY": "s", "CRYPTO_WATCHLIST": "BTC/USD", "CRYPTO_PAPER_EXECUTION_ENABLED": "true",
                **extra}

    def test_defaults_are_legacy_and_keep_the_reviewed_hash(self):
        cfg = Config.from_env(self.env())
        self.assertIs(cfg.crypto_stacked_entries_enabled, False)
        self.assertEqual((cfg.crypto_min_entry_spacing_minutes, cfg.crypto_stop_cooldown_minutes,
                          cfg.crypto_max_hold_minutes), (0, 0, 0))
        self.assertEqual((cfg.crypto_stop_pct, cfg.crypto_target_pct, cfg.crypto_risk_per_trade_usd,
                          cfg.crypto_max_symbol_notional_usd), (D(0),) * 4)
        self.assertIsNone(cfg.crypto_entry_exit_policy())
        blank = Config.from_env(self.env(**{k: "" for k in POLICY_ENV}))
        self.assertEqual(cfg.review_hash(), blank.review_hash())
        self.assertIsNone(cfg.public()["crypto_entry_exit_policy"])

    def test_env_values_parse_and_every_key_changes_the_hash(self):
        full = Config.from_env(self.env(**POLICY_ENV))
        self.assertEqual(full.crypto_stop_pct, D("0.02"))
        self.assertEqual(full.crypto_target_pct, D("0.04"))
        self.assertEqual(full.crypto_risk_per_trade_usd, D("12.5"))
        self.assertEqual(full.crypto_max_hold_minutes, 240)
        self.assertEqual(full.crypto_min_entry_spacing_minutes, 15)
        self.assertEqual(full.crypto_stop_cooldown_minutes, 30)
        self.assertEqual(full.crypto_max_symbol_notional_usd, D("1000"))
        self.assertEqual(sorted(full.crypto_entry_exit_policy()), sorted(POLICY_ENV))
        self.assertNotEqual(full.review_hash(), Config.from_env(self.env()).review_hash())
        for key, other in (("CRYPTO_STACKED_ENTRIES_ENABLED", "true"), ("CRYPTO_MIN_ENTRY_SPACING_MINUTES", "20"),
                           ("CRYPTO_MAX_SYMBOL_NOTIONAL_USD", "900"), ("CRYPTO_STOP_COOLDOWN_MINUTES", "45"),
                           ("CRYPTO_STOP_PCT", "0.015"), ("CRYPTO_TARGET_PCT", "0.03"),
                           ("CRYPTO_RISK_PER_TRADE_USD", "10"), ("CRYPTO_MAX_HOLD_MINUTES", "120")):
            with self.subTest(key=key):
                changed = Config.from_env(self.env(**{**POLICY_ENV, key: other}))
                self.assertNotEqual(changed.review_hash(), full.review_hash())

    def test_invalid_values_are_refused(self):
        bad = {"CRYPTO_STACKED_ENTRIES_ENABLED": "maybe", "CRYPTO_MAX_HOLD_MINUTES": "1441",
               "CRYPTO_MIN_ENTRY_SPACING_MINUTES": "15.5", "CRYPTO_STOP_COOLDOWN_MINUTES": "-1",
               "CRYPTO_STOP_PCT": "0.5", "CRYPTO_TARGET_PCT": "0.001", "CRYPTO_RISK_PER_TRADE_USD": "26",
               "CRYPTO_MAX_SYMBOL_NOTIONAL_USD": "1001", "CRYPTO_STOP_PCT ": "abc"}
        for key, value in bad.items():
            with self.subTest(key=key), self.assertRaises(ConfigError):
                Config.from_env(self.env(**{key.strip(): value}))
        with self.assertRaises(ConfigError):
            Config.from_env(self.env(CRYPTO_STOP_PCT="nan"))


class ExitTests(unittest.TestCase):
    policy = {"stop_pct": D("0.02"), "target_pct": D("0.04"), "max_hold_seconds": 240 * 60}

    def decide(self, bid, *, age=0, ranked=False, policy=None, entry="100"):
        position = held(entry, opened=NOW - timedelta(seconds=age))
        return protection_decision(quote(bid), position, now=NOW, time_and_profit=ranked,
                                   **(self.policy if policy is None else policy))

    def test_legacy_stop_fires_near_half_percent_but_wide_stop_does_not(self):
        legacy = protection_decision(quote("99.2"), held(), now=NOW)
        self.assertEqual(legacy["reason"], "stop_hit")
        self.assertIsNone(self.decide("99.2"))
        self.assertIsNone(self.decide("98.01"))
        self.assertEqual(self.decide("98.00")["reason"], "stop_hit")
        self.assertEqual(self.decide("97")["reason"], "stop_hit")

    def test_target_is_gross_four_percent_and_replaces_net_take_profit(self):
        self.assertEqual(self.decide("104")["reason"], "take_profit")
        self.assertIsNone(self.decide("103.9"))
        # Legacy ranked net take-profit (+1% net) is suppressed while a target is set.
        self.assertIsNone(self.decide("102", ranked=True))
        legacy = protection_decision(quote("102"), held(), now=NOW, time_and_profit=True)
        self.assertEqual(legacy["reason"], "take_profit_net")

    def test_max_hold_uses_the_configured_minutes(self):
        self.assertIsNone(self.decide("100", age=3600))
        self.assertEqual(self.decide("100", age=240 * 60)["reason"], "maximum_hold_exit")
        # Ranked mode: 900 s is no longer the hard exit.
        self.assertIsNone(self.decide("99.9", age=901, ranked=True))
        self.assertEqual(self.decide("99.9", age=240 * 60, ranked=True)["reason"], "maximum_hold_exit")
        legacy = protection_decision(quote("99.9"), held(opened=NOW - timedelta(seconds=901)), now=NOW,
                                     time_and_profit=True)
        self.assertEqual(legacy["reason"], "maximum_hold_exit")

    def test_break_even_timer_is_kept_in_ranked_mode(self):
        out = self.decide("100.9", age=301, ranked=True)
        self.assertEqual(out["reason"], "time_exit_net_nonnegative")

    def test_policy_from_config(self):
        cfg = Config.from_env({"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true", "ALPACA_API_KEY": "k",
                               "ALPACA_SECRET_KEY": "s", **POLICY_ENV})
        self.assertEqual(exit_policy_from_config(cfg), self.policy)
        off = Config.from_env({"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true", "ALPACA_API_KEY": "k",
                               "ALPACA_SECRET_KEY": "s"})
        self.assertEqual(exit_policy_from_config(off), {"stop_pct": D(0), "target_pct": D(0), "max_hold_seconds": 0})


class LoopTests(unittest.TestCase):
    def loop(self, directory, **changes):
        cfg = policy_config(directory, **changes)
        transport = AccountTransport()
        journal = Journal(cfg.db_path)
        return CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport), transport, journal, cfg

    def run_rising(self, loop):
        out = None
        for item in rising_watches():
            out = loop.cycle(item)
        return out

    def test_risk_based_size_stop_and_cap(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = self.loop(d)
            self.run_rising(loop)
            order = buys(transport)[0]["payload"]
            notional = D(order["qty"]) * D(order["limit_price"])
            self.assertTrue(D("490") < notional < D("510"), notional)  # 12.5 / (2% + 2 x 0.25% fees)
            self.assertLessEqual(notional, D("1000"))
            stop = loop.positions[PAIR]["stop_price"]
            self.assertAlmostEqual(float(D(stop)), float(D(order["limit_price"]) * D("0.98")), places=2)

    def test_without_risk_budget_practice_notional_still_sizes_the_order(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = self.loop(d, crypto_risk_per_trade_usd=D(0), crypto_stop_pct=D(0),
                                              crypto_target_pct=D(0), crypto_max_symbol_notional_usd=D(0))
            self.run_rising(loop)
            order = buys(transport)[0]["payload"]
            self.assertGreater(D(order["qty"]) * D(order["limit_price"]), D("900"))

    def test_symbol_cap_limits_size_and_blocks_at_the_cap(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = self.loop(d, crypto_risk_per_trade_usd=D(0), crypto_max_symbol_notional_usd=D("300"),
                                              crypto_stacked_entries_enabled=True, crypto_min_entry_spacing_minutes=0)
            self.run_rising(loop)
            order = buys(transport)[0]["payload"]
            self.assertLessEqual(D(order["qty"]) * D(order["limit_price"]), D("300"))
            self.assertGreater(D(order["qty"]) * D(order["limit_price"]), D("290"))
            # At the cap a second buy is refused with its own reason.
            loop.positions[PAIR] = held("100", "3")
            quote_ = quote("101")
            decision = {"reason": "momentum_rise", "rule": "r", "action": "buy", "order": {
                "symbol": PAIR, "side": "buy", "type": "limit", "time_in_force": "gtc", "qty": "1",
                "limit_price": "101.02"}}
            from momentum.crypto_paper_loop import CryptoPaperError
            with self.assertRaises(CryptoPaperError) as ctx:
                loop._entry_order(decision["order"], quote_, loop._risk_cfg())
            self.assertEqual(str(ctx.exception), "crypto_symbol_notional_cap")

    def test_pending_buy_counts_as_an_open_position(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = self.loop(d)
            loop.pending["mlab_x"] = {"symbol": PAIR, "side": "buy", "qty": "5", "limit_price": "100",
                                      "client_order_id": "mlab_x", "rejected": False}
            self.assertEqual(loop._entry_block(PAIR, NOW), "crypto_position_open")
            self.assertEqual(loop._symbol_notional(PAIR), D("500"))
            loop.pending["mlab_x"]["rejected"] = True
            self.assertIsNone(loop._entry_block(PAIR, NOW))

    def test_stacking_is_off_by_default_and_a_held_pair_is_not_re_bought(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = self.loop(d, crypto_min_entry_spacing_minutes=0)
            self.run_rising(loop)
            self.assertEqual(len(buys(transport)), 1)
            for index, (bid, ask) in enumerate((("100.9", "100.92"), ("101.2", "101.22"), ("101.5", "101.52"))):
                moment = NOW + timedelta(seconds=30 + index * 2)
                loop.clock = lambda moment=moment: moment
                out = loop.cycle(watch(moment, bid, ask, age_ms=100))
                self.assertEqual([row["reason"] for row in out["decisions"]], ["crypto_position_open"])
            self.assertEqual(len(buys(transport)), 1)
            self.assertEqual(loop._entry_block(PAIR, NOW), "crypto_position_open")

    def test_enabling_stacking_removes_only_the_open_position_block(self):
        with tempfile.TemporaryDirectory() as d:
            loop, _, _, _ = self.loop(d, crypto_stacked_entries_enabled=True, crypto_min_entry_spacing_minutes=0)
            loop.positions[PAIR] = held()
            loop.pending["mlab_x"] = {"symbol": PAIR, "side": "buy", "qty": "1", "limit_price": "100",
                                      "client_order_id": "mlab_x"}
            self.assertIsNone(loop._entry_block(PAIR, NOW))

    def test_submit_refuses_a_buy_on_a_held_pair_even_if_the_cycle_check_is_bypassed(self):
        from momentum.crypto_paper_loop import CryptoPaperError
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = self.loop(d)
            self.run_rising(loop)
            decision = {"reason": "momentum_rise", "rule": "r", "action": "buy", "order": {
                "symbol": PAIR, "side": "buy", "type": "limit", "time_in_force": "gtc", "qty": "1",
                "limit_price": "100.82", "stop_price": "98", "protective": False, "anchor": "1"}}
            q = {"pair": PAIR, "bid": D("100.8"), "ask": D("100.82"), "mid": D("100.81"),
                 "source_at": NOW, "age_ms": 0}
            with self.assertRaises(CryptoPaperError) as ctx:
                loop._submit(decision, q, loop._limits(loop._risk_cfg()))
            self.assertEqual(str(ctx.exception), "crypto_position_open")
            self.assertEqual(len(buys(transport)), 1)

    def test_min_spacing_between_entries_on_one_symbol(self):
        with tempfile.TemporaryDirectory() as d:
            loop, _, _, _ = self.loop(d, crypto_stacked_entries_enabled=True)
            self.run_rising(loop)
            self.assertEqual(loop._last_entry_at[PAIR], NOW)
            self.assertEqual(loop._entry_block(PAIR, NOW + timedelta(minutes=14, seconds=59)), "crypto_entry_spacing")
            self.assertIsNone(loop._entry_block(PAIR, NOW + timedelta(minutes=15)))
        with tempfile.TemporaryDirectory() as d:
            loop, _, _, _ = self.loop(d, crypto_stacked_entries_enabled=True, crypto_min_entry_spacing_minutes=0)
            self.run_rising(loop)
            self.assertIsNone(loop._entry_block(PAIR, NOW))

    def test_stop_exit_starts_the_symbol_cooldown_and_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, journal, cfg = self.loop(d, crypto_min_entry_spacing_minutes=0)
            self.run_rising(loop)
            self.assertEqual(len(buys(transport)), 1)
            entry = loop.positions[PAIR]["entry"]
            moment = NOW + timedelta(minutes=2)
            loop.clock = lambda: moment
            crash = watch(moment, str(entry * D("0.97")), str(entry * D("0.97") + D("0.02")), age_ms=100)
            transport.market_price = str(entry * D("0.97"))
            out = loop.cycle(crash)
            sells = [c for c in transport.calls if c["method"] == "POST" and c["payload"]["side"] == "sell"]
            self.assertEqual(len(sells), 1, out["decisions"])
            self.assertEqual(loop.last_fill["reason"], "stop_hit")
            self.assertNotIn(PAIR, loop.positions)
            self.assertEqual(loop._stop_cooldown_until[PAIR], moment + timedelta(minutes=30))
            self.assertEqual(loop._entry_block(PAIR, moment + timedelta(minutes=29)), "crypto_stop_cooldown")
            self.assertIsNone(loop._entry_block(PAIR, moment + timedelta(minutes=30)))
            restarted = CryptoPaperLoop(cfg, journal=journal, clock=lambda: moment, transport=AccountTransport())
            self.assertEqual(restarted._stop_cooldown_until[PAIR], moment + timedelta(minutes=30))
            self.assertEqual(restarted._last_entry_at[PAIR], NOW)

    def test_non_stop_exit_does_not_start_a_cooldown(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = self.loop(d, crypto_min_entry_spacing_minutes=0)
            self.run_rising(loop)
            moment = NOW + timedelta(minutes=241)
            loop.clock = lambda: moment
            loop.cycle(watch(moment, "100.8", "100.82", age_ms=100))
            self.assertEqual(loop.last_fill["reason"], "maximum_hold_exit")
            self.assertNotIn(PAIR, loop._stop_cooldown_until)

    def test_wide_stop_holds_through_a_one_percent_dip(self):
        with tempfile.TemporaryDirectory() as d:
            loop, transport, _, _ = self.loop(d)
            self.run_rising(loop)
            entry = loop.positions[PAIR]["entry"]
            moment = NOW + timedelta(minutes=1)
            loop.clock = lambda: moment
            dip = entry * D("0.99")
            loop.cycle(watch(moment, str(dip), str(dip + D("0.02")), age_ms=100))
            sells = [c for c in transport.calls if c["method"] == "POST" and c["payload"]["side"] == "sell"]
            self.assertEqual(sells, [])
            self.assertIn(PAIR, loop.positions)


if __name__ == "__main__":
    unittest.main()
