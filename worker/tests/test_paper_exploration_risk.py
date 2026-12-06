"""Paper exploration uses verified capital and retains hard risk budgets."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
from decimal import Decimal as D
from hashlib import sha256
import json
import unittest

from momentum.crypto_paper_strategy import decide_crypto, quote_from_row
from momentum.models import InputError, plain
from momentum.paper_risk import (CRYPTO_PAPER_FEED, FOREX_PRACTICE_FEED,
                                PaperIntent, RiskState, check_paper_intent, limits_for_risk)
from momentum.risk import RiskConfig, RiskManager, paper_allocation_notional
from tests.test_risk import NOW, valid_account, valid_intent, valid_quote


class ExplorationSizingTests(unittest.TestCase):
    def setUp(self):
        self.config = RiskConfig(paper_exploration_enabled=True)

    def test_allocation_uses_equity_fraction_and_real_buying_power(self):
        self.assertEqual(paper_allocation_notional(self.config, account_equity="100000",
                                                  buying_power="80000"), D("1000"))
        self.assertEqual(paper_allocation_notional(self.config, account_equity="100000",
                                                  buying_power="123.40"), D("123.40"))
        self.assertEqual(paper_allocation_notional(self.config, account_equity="100000",
                                                  buying_power="0"), D(0))
        tighter = replace(self.config, max_notional="300")
        self.assertEqual(paper_allocation_notional(tighter, account_equity="100000",
                                                  buying_power="80000"), D("300"))

    def test_unknown_or_invalid_capital_is_not_invented(self):
        for equity, power in ((None, "100"), ("NaN", "100"), ("100", None),
                              ("100", "-1"), ("100", "Infinity"), (True, "10")):
            with self.subTest(equity=equity, power=power), self.assertRaises(InputError):
                paper_allocation_notional(self.config, account_equity=equity, buying_power=power)

    def test_config_stays_paper_and_legacy_hashes_are_stable(self):
        original = RiskConfig()
        legacy = asdict(original)
        legacy.pop("paper_exploration_enabled")
        legacy.pop("paper_order_equity_fraction")
        expected = sha256(json.dumps(plain(legacy), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(original.config_id, expected)
        self.assertNotEqual(original.config_id, self.config.config_id)
        for updates in ({"mode": "live"}, {"paper_exploration_enabled": "true"},
                        {"paper_order_equity_fraction": "0"}, {"paper_order_equity_fraction": "NaN"}):
            with self.subTest(updates=updates), self.assertRaises(ValueError):
                RiskConfig(**updates)


class ExplorationStockRiskTests(unittest.TestCase):
    def setUp(self):
        self.manager = RiskManager(RiskConfig(paper_exploration_enabled=True))
        self.account = {**valid_account(), "equity": "100000", "buying_power": "80000"}
        self.intent = {**valid_intent(), "entry_limit": "1", "limit_price": "1",
                       "stop_price": "0.9", "target_price": "1.01",
                       "liquidity_volume": 1}
        self.quote = {**valid_quote(), "bid": "0.999", "ask": "1"}

    def assess(self, **flags):
        return self.manager.assess(self.intent, self.account, self.quote, NOW,
                                   connected=flags.pop("connected", True),
                                   reconciled=flags.pop("reconciled", True), **flags)

    def test_exploratory_signal_is_sized_by_stop_risk(self):
        result = self.assess()
        self.assertTrue(result.accepted, result.to_dict())
        self.assertEqual(result.intent["qty"], 208)
        self.assertEqual(D(result.intent["notional"]), D(208))
        self.assertLessEqual(D(result.intent["planned_risk"]), D(25))
        self.assertFalse(self.manager.locked)
        self.assertFalse(result.intent["live_enabled"])
        self.assertTrue(result.intent["paper_only"])
        self.assertTrue(result.metrics["daily_loss_limit_enforced"])

    def test_same_day_lock_and_fees_disable_exploration(self):
        self.account.update(realized_pnl="-70", unrealized_pnl="-1", fees="4")
        self.assertIn("daily_loss_limit", self.assess().reasons)
        self.assertTrue(self.manager.locked)
        self.account = valid_account()
        self.manager._daily_locks["2026-10-16"] = "daily_loss_limit"
        self.assertIn("daily_loss_limit", self.assess().reasons)

    def test_equity_slot_and_original_freshness_still_veto_exploration(self):
        self.account["position_qty"] = 1
        self.assertIn("existing_exposure", self.assess().reasons)
        self.account["position_qty"] = 0
        self.account["open_order_qty"] = 1
        self.assertIn("existing_exposure", self.assess().reasons)
        self.account["open_order_qty"] = 0
        self.quote["timestamp"] = "2026-10-16T13:20:00Z"
        self.assertIn("stale_quote", self.assess().reasons)
        self.quote["timestamp"] = NOW
        self.account["as_of"] = "2026-10-16T13:20:00Z"
        self.assertIn("stale_or_future_account", self.assess().reasons)

    def test_large_overrides_cannot_increase_absolute_notional_or_loss(self):
        self.manager = RiskManager(RiskConfig(paper_exploration_enabled=True, per_trade_risk="250",
                                              max_daily_loss="500", max_notional="5000"))
        self.intent.update(entry_limit="50", limit_price="50", stop_price="49.99", target_price="51")
        self.quote.update(bid="49.99", ask="50")
        self.assertEqual(D(self.assess().intent["notional"]), D("1000"))
        self.account["realized_pnl"] = "-75"
        self.assertIn("daily_loss_limit", self.assess().reasons)

    def test_broker_buying_power_still_bounds_quantity(self):
        self.account["buying_power"] = "23.50"
        self.assertEqual(self.assess().intent["qty"], 23)
        self.account["buying_power"] = "0"
        self.assertFalse(self.assess().accepted)

    def test_manual_stop_live_mode_and_unreconciled_account_still_block(self):
        for flags, reason in (({"kill_switch": True}, "kill_switch_latched"),
                              ({"halt_new_entries": True}, "new_entries_halted"),
                              ({"connected": False}, "feed_disconnected"),
                              ({"reconciled": False}, "reconciliation_required")):
            with self.subTest(flags=flags):
                self.manager = RiskManager(RiskConfig(paper_exploration_enabled=True))
                result = self.assess(**flags)
                self.assertIn(reason, result.reasons)
        self.manager = RiskManager(RiskConfig(paper_exploration_enabled=True))
        self.account["mode"] = "live"
        self.assertIn("live_mode_forbidden", self.assess().reasons)

    def test_future_crossed_and_nonfinite_values_still_block(self):
        self.quote["timestamp"] = self.quote["received_at"] = "2026-10-16T13:35:02Z"
        self.assertIn("future_quote", self.assess().reasons)
        self.quote["timestamp"] = self.quote["received_at"] = NOW
        self.quote["bid"] = "2"
        self.assertIn("crossed_quote", self.assess().reasons)
        self.quote["bid"] = "0.8"
        self.account["equity"] = "NaN"
        self.assertFalse(self.assess().accepted)


class ExplorationSharedScreenTests(unittest.TestCase):
    def setUp(self):
        self.config = RiskConfig(paper_exploration_enabled=True)
        self.limits = replace(limits_for_risk(self.config, feed=CRYPTO_PAPER_FEED), ranked_crypto_pair="DOGE/USD")
        self.intent = PaperIntent("DOGE/USD", D("500"), D("0.1"), "paper-exploration-1")
        self.state = RiskState(D("0"), D("0"), 0, 0, False, frozenset())

    def test_catalog_pair_approval_requires_fresh_evidence_and_all_caps(self):
        self.assertEqual(check_paper_intent(self.intent, self.state, self.limits),
                         (True, "approved_for_paper_only"))
        for changes, reason in (({"exposure": D("951")}, "exposure_limit"),
                                ({"realized_daily_pnl": D("-75")}, "daily_loss_limit"),
                                ({"open_positions": 3}, "position_limit"),
                                ({"feed_age_ms": 600000}, "stale_or_invalid_feed")):
            with self.subTest(changes=changes):
                self.assertEqual(check_paper_intent(self.intent, replace(self.state, **changes), self.limits),
                                 (False, reason))
        self.assertFalse(check_paper_intent(self.intent, self.state,
                                           replace(self.limits, ranked_crypto_pair=None))[0])

    def test_manual_stop_duplicates_invalid_values_and_venue_still_block(self):
        for state in (replace(self.state, kill_switch=True),
                      replace(self.state, seen_order_ids=frozenset({self.intent.client_order_id})),
                      replace(self.state, exposure=D("NaN")),
                      replace(self.state, feed_age_ms=-1)):
            with self.subTest(state=state):
                self.assertFalse(check_paper_intent(self.intent, state, self.limits)[0])
        self.assertFalse(check_paper_intent(self.intent, self.state,
                         replace(self.limits, feed=FOREX_PRACTICE_FEED))[0])
        self.assertFalse(check_paper_intent(replace(self.intent, symbol="EUR/USD"),
                                          self.state, self.limits)[0])


class ExplorationCryptoDecisionTests(unittest.TestCase):
    def setUp(self):
        self.risk = RiskConfig(paper_exploration_enabled=True)
        self.quote = {"pair": "DOGE/USD", "bid": D("0.09991"), "ask": D("0.10011"),
                      "mid": D("0.10001"), "age_ms": 1000,
                      "source_at": datetime(2026, 12, 5, tzinfo=timezone.utc)}

    def decide(self, history=("0.10000", "0.09990"), **kwargs):
        return decide_crypto(self.quote, [D(x) for x in history], None,
                             risk_cfg=self.risk, exposure=D(0), open_positions=0,
                             realized_pnl=D(0), account_equity=kwargs.get("equity", "100000"),
                             buying_power=kwargs.get("buying_power", "80000"))

    def test_net_rise_can_trade_without_monotonic_or_percentage_requirement(self):
        result = self.decide()
        self.assertEqual(result["action"], "buy", result)
        quantity = D(result["order"]["qty"])
        self.assertGreater(quantity, 0)
        self.assertLessEqual(quantity * self.quote["ask"], 1000)

    def test_movement_requires_observed_history_not_synthetic_prices(self):
        self.assertEqual(self.decide(history=())["reason"], "momentum_history_short")
        self.assertEqual(self.decide(history=("0.11",))["reason"], "momentum_not_rising")
        self.assertEqual(self.decide(history=("0.10001",))["reason"], "momentum_not_rising")

    def test_new_movement_can_add_to_a_held_pair_but_stop_still_exits(self):
        position = {"qty": D("100"), "entry": D("0.1")}
        result = decide_crypto(self.quote, [D("0.10000")], position,
                               risk_cfg=self.risk, exposure=D("10"), open_positions=1,
                               realized_pnl=D("0"), account_equity="100000", buying_power="5000")
        self.assertEqual(result["action"], "buy")
        stopped = {**self.quote, "mid": D("0.098"), "bid": D("0.097"), "ask": D("0.099")}
        result = decide_crypto(stopped, [D("0.10000")], position,
                               risk_cfg=self.risk, exposure=D("10"), open_positions=1,
                               realized_pnl=D("0"), account_equity="100000", buying_power="5000")
        self.assertEqual(result["action"], "sell")
        self.assertEqual(D(result["order"]["qty"]), D("100"))

    def test_missing_account_is_visible_and_zero_buying_power_cannot_create_funds(self):
        self.assertEqual(self.decide(equity=None)["reason"], "paper_account_unavailable")
        self.assertEqual(self.decide(buying_power=None)["reason"], "paper_account_unavailable")
        self.assertEqual(self.decide(buying_power="0")["action"], "hold")

    def test_invalid_accounting_or_quote_cannot_create_an_exploration_order(self):
        for field, value in (("bid", D("NaN")), ("ask", D("-1")), ("age_ms", -1)):
            original = self.quote[field]
            self.quote[field] = value
            with self.subTest(field=field):
                self.assertEqual(self.decide()["reason"], "invalid_crypto_input")
            self.quote[field] = original
        result = decide_crypto(self.quote, [D("0.10000")], None,
                               risk_cfg=self.risk, exposure=D("NaN"), open_positions=0,
                               realized_pnl=D("0"), account_equity="100000", buying_power="5000")
        self.assertEqual(result["reason"], "invalid_crypto_input")

    def test_stale_valid_quote_is_advisory_but_invalid_chronology_is_rejected(self):
        row = {"pair": "DOGE/USD", "status": "stale", "bid": "0.1", "ask": "0.101",
               "source_at": "2026-12-05T10:00:00Z", "received_at": "2026-12-05T10:00:01Z"}
        now = datetime(2026, 12, 5, 10, 5, tzinfo=timezone.utc)
        self.assertIsNone(quote_from_row(row, now=now))
        stale = quote_from_row(row, now=now, paper_exploration_enabled=True)
        self.assertIsNotNone(stale)
        self.quote = stale
        self.assertEqual(self.decide()["reason"], "stale_quote")
        row["source_at"] = "2026-12-05T10:06:00Z"
        self.assertIsNone(quote_from_row(row, now=now, paper_exploration_enabled=True))


if __name__ == "__main__":
    unittest.main()
