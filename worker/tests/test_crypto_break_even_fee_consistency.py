"""PAPER-ONLY: the time_exit_net_nonnegative break-even exit uses the settlement
fee math (0.25% taker on both sides), and its order is a limit IOC at the
fee-inclusive break-even price so a fill below the decision bid cannot record a
loss under the break-even label.

Reproduces the Dec 7 BTC/USD trade: gross buy 0.010555205 @ 47,571.40, net held
0.010531983; decision bid 47,800.18; market IOC fill 47,780.111; recorded pnl
-0.1646106388622825.
"""
from datetime import timedelta
from decimal import Decimal
import tempfile
import unittest
from urllib.parse import urlsplit

from momentum.crypto_costs import break_even_exit_price, exit_net_pnl, net_sale_proceeds, position_cost
from momentum.crypto_execution import PAPER_HOST
from momentum.crypto_paper_loop import CryptoPaperLoop
from momentum.crypto_paper_strategy import exit_policy_from_config, protection_decision
from momentum.journal import Journal
from test_crypto_paper_autopilot import NOW, Transport, ready
from test_crypto_paper_execution import asset_read

D = Decimal
PAIR = "BTC/USD"
GROSS_BUY = D("0.010555205")
NET_QTY = D("0.010531983")
ENTRY = D("47571.4")
DECISION_BID = D("47800.18")
MARKET_FILL = D("47780.111")
RECORDED_PNL = D("-0.1646106388622825")
BASIS = GROSS_BUY * ENTRY


def btc_held(opened_seconds_ago=23 * 60):
    return {"qty": NET_QTY, "entry": ENTRY, "cost_basis_usd": BASIS,
            "opened_at": (NOW - timedelta(seconds=opened_seconds_ago)).isoformat(),
            "sell_anchor": "btc-fixture"}


def btc_quote(bid, spread=D("11.92")):
    bid = D(bid)
    return {"pair": PAIR, "bid": bid, "ask": bid + spread, "mid": bid + spread / 2,
            "source_at": NOW, "age_ms": 0}


class _LimitAwareBroker(Transport):
    """Market sells fill at the slipped price; limit sells fill only at or above the limit."""

    def __init__(self):
        super().__init__()
        self.held_qty = NET_QTY
        self.market_price = str(MARKET_FILL)

    def __call__(self, method, url, headers, payload):
        host = urlsplit(url)
        if host.hostname != PAPER_HOST:
            raise AssertionError("order host " + str(host.hostname))
        if method == "GET" and host.path == "/v2/positions/BTCUSD":
            return asset_read(method, url, qty=self.held_qty, available=self.held_qty)
        if method == "GET" and host.path == "/v2/assets/BTCUSD":
            return {**asset_read(method, url), "min_order_size": "0.000001", "min_trade_increment": "0.000000001"}
        self.calls.append({"method": method, "url": url, "payload": dict(payload)})
        ordered = D(payload["qty"])
        if payload["type"] == "limit":
            limit = D(payload["limit_price"])
            if limit > DECISION_BID:
                return {"id": "paper-x", "status": "canceled", "symbol": "BTCUSD", "qty": payload["qty"],
                        "side": payload["side"], "type": "limit", "filled_qty": "0",
                        "time_in_force": payload["time_in_force"], "client_order_id": payload["client_order_id"]}
            price = max(limit, MARKET_FILL)
        else:
            price = MARKET_FILL
        self.held_qty -= ordered
        return {"id": "paper-1", "status": "filled", "symbol": "BTCUSD", "qty": payload["qty"],
                "side": payload["side"], "type": payload["type"], "filled_qty": payload["qty"],
                "filled_avg_price": str(price), "time_in_force": payload["time_in_force"],
                "client_order_id": payload["client_order_id"]}


class FeeConsistencyTests(unittest.TestCase):
    def test_settlement_pnl_reproduces_recorded_btc_loss(self):
        self.assertEqual(exit_net_pnl(NET_QTY, MARKET_FILL, BASIS), RECORDED_PNL)
        self.assertEqual(net_sale_proceeds(NET_QTY, MARKET_FILL) - BASIS, RECORDED_PNL)

    def test_decision_and_settlement_share_one_formula(self):
        held = btc_held()
        out = protection_decision(btc_quote(DECISION_BID), held, now=NOW, time_and_profit=True, max_hold_seconds=240 * 60)
        self.assertEqual(out["reason"], "time_exit_net_nonnegative")
        self.assertEqual(D(out["projected_net_pnl"]), exit_net_pnl(NET_QTY, DECISION_BID, BASIS))
        self.assertEqual(D(out["projected_net_return"]), exit_net_pnl(NET_QTY, DECISION_BID, BASIS) / position_cost(held))
        self.assertGreater(D(out["projected_net_pnl"]), 0)

    def test_break_even_price_is_fee_inclusive_on_both_sides(self):
        floor = break_even_exit_price(NET_QTY, BASIS)
        self.assertGreaterEqual(exit_net_pnl(NET_QTY, floor, BASIS), 0)
        self.assertLess(exit_net_pnl(NET_QTY, floor - D("0.000001"), BASIS), 0)
        self.assertTrue(MARKET_FILL < floor < DECISION_BID, floor)

    def test_break_even_exit_is_a_limit_ioc_at_the_floor(self):
        out = protection_decision(btc_quote(DECISION_BID), btc_held(), now=NOW, time_and_profit=True, max_hold_seconds=240 * 60)
        self.assertEqual(out["order"]["type"], "limit")
        self.assertEqual(out["order"]["time_in_force"], "ioc")
        self.assertEqual(D(out["order"]["limit_price"]), break_even_exit_price(NET_QTY, BASIS))
        self.assertTrue(out["order"]["protective"])

    def test_bid_between_price_break_even_and_fee_break_even_does_not_exit(self):
        # Price is above entry but net of both fees is negative: no break-even exit.
        out = protection_decision(btc_quote("47700"), btc_held(), now=NOW, time_and_profit=True, max_hold_seconds=240 * 60)
        self.assertIsNone(out)

    def test_other_protective_exits_stay_market_orders(self):
        held = btc_held()
        stop = protection_decision(btc_quote("46000"), held, now=NOW, time_and_profit=True)
        self.assertEqual((stop["reason"], stop["order"]["type"]), ("stop_hit", "market"))
        target = protection_decision(btc_quote(ENTRY * D("1.05")), held, now=NOW, time_and_profit=True,
                                     target_pct=D("0.04"))
        self.assertEqual((target["reason"], target["order"]["type"]), ("take_profit", "market"))


class LoopFillTests(unittest.TestCase):
    def loop(self, directory):
        cfg = ready(directory, crypto_universe_mode="dynamic", crypto_max_hold_minutes=240)
        broker = _LimitAwareBroker()
        journal = Journal(cfg.db_path)
        loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=broker)
        loop.positions[PAIR] = btc_held()
        return loop, broker

    def test_old_market_exit_records_the_loss(self):
        with tempfile.TemporaryDirectory() as d:
            loop, broker = self.loop(d)
            quote = btc_quote(DECISION_BID)
            market = {"action": "sell", "reason": "time_exit_net_nonnegative", "order": {
                "symbol": PAIR, "side": "sell", "type": "market", "time_in_force": "ioc",
                "qty": str(NET_QTY), "price": str(DECISION_BID), "protective": True}}
            row = loop._submit(market, quote, loop._limits(loop._risk_cfg()))
            self.assertEqual(D(row["pnl"]), RECORDED_PNL)

    def test_new_limit_exit_cannot_record_a_loss(self):
        with tempfile.TemporaryDirectory() as d:
            loop, broker = self.loop(d)
            quote = btc_quote(DECISION_BID)
            decision = protection_decision(quote, loop.positions[PAIR], now=NOW, time_and_profit=True,
                                           **exit_policy_from_config(loop.config))
            row = loop._submit(decision, quote, loop._limits(loop._risk_cfg()))
            sent = [c["payload"] for c in broker.calls if c["method"] == "POST"][-1]
            self.assertEqual(sent["type"], "limit")
            self.assertEqual(D(sent["limit_price"]), break_even_exit_price(NET_QTY, BASIS))
            self.assertGreaterEqual(D(row["pnl"]), 0)


if __name__ == "__main__":
    unittest.main()
