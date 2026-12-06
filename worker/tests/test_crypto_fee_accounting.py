"""Paper order economics from Alpaca-shaped fills and position reads."""
from datetime import timedelta
from decimal import Decimal as D
from io import BytesIO
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import urlsplit

from momentum.crypto_costs import position_stop_bid
from momentum.crypto_execution import PAPER_HOST, CryptoPaperError
from momentum.crypto_paper_loop import CryptoPaperLoop, RUN_ID
from momentum.crypto_paper_strategy import decide_crypto, protection_decision
from momentum.journal import Journal
from test_crypto_paper_execution import SATURDAY, asset_read, crypto_ready


PAIR = "ETH/USD"
GROSS = D("0.591645959")
NET = D("0.590166844")
PRICE = D("1690.20")


def quote(now, bid, ask=None):
    bid, ask = D(bid), D(ask or bid)
    return {"pair": PAIR, "bid": bid, "ask": ask, "mid": (bid + ask) / 2,
            "source_at": now - timedelta(milliseconds=200), "age_ms": 200}


class PaperBroker:
    def __init__(self, test):
        self.test = test
        self.now = SATURDAY
        self.qty = D(0)
        self.available = D(0)
        self.orders = []
        self.buy_fill = GROSS
        self.buy_received = NET
        self.sell_price = D("1670")
        self.report_position = True
        self.report_fill_time = True

    def __call__(self, method, url, headers, payload):
        host = urlsplit(url)
        self.test.assertEqual(host.netloc, PAPER_HOST)
        if method == "GET" and host.path == "/v2/positions/ETHUSD":
            if not self.report_position:
                raise HTTPError(url, 404, "missing paper position", {}, BytesIO(b"{}"))
            return asset_read(method, url, qty=self.qty, available=self.available)
        if method == "GET" and host.path == "/v2/assets/ETHUSD":
            return {**asset_read(method, url), "min_order_size": "0.001", "min_trade_increment": "0.000001"}
        self.test.assertEqual((method, host.path), ("POST", "/v2/orders"))
        self.orders.append(dict(payload))
        ordered = D(payload["qty"])
        if payload["side"] == "buy":
            filled = self.buy_fill
            self.qty += self.buy_received
            self.available += self.buy_received
            price = PRICE
        else:
            self.test.assertLessEqual(ordered, self.available)
            self.assert_increment(ordered)
            filled, price = ordered, self.sell_price
            self.qty -= filled
            self.available -= filled
        order = {**payload, "symbol": "ETHUSD", "id": f"paper-{len(self.orders)}",
                 "status": "filled" if ordered == filled else "canceled",
                 "filled_qty": str(filled), "filled_avg_price": str(price)}
        if self.report_fill_time:
            order["filled_at"] = self.now.isoformat()
        return order

    def assert_increment(self, qty):
        self.test.assertEqual(qty % D("0.000001"), D(0))


class CryptoFeeAccountingTests(unittest.TestCase):
    def make_loop(self, directory):
        cfg = crypto_ready(directory)
        broker = PaperBroker(self)
        clock = lambda: broker.now
        loop = CryptoPaperLoop(cfg, clock=clock, journal=Journal(cfg.db_path), transport=broker)
        return loop, broker

    def submit(self, loop, market, side, qty):
        order = {"symbol": PAIR, "side": side, "qty": str(qty)}
        if side == "buy":
            order.update(type="limit", limit_price=str(PRICE), time_in_force="ioc")
        else:
            order.update(type="market", price=str(market["bid"]), time_in_force="ioc", protective=True)
        return loop._submit({"action": side, "reason": "regression_fixture", "order": order},
                            market, loop._limits(loop._risk_cfg()))

    def test_eth_buy_sell_reservation_fee_basis_dust_and_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.make_loop(directory)
            bought = self.submit(loop, quote(broker.now, "1690.10", "1690.20"), "buy", GROSS)
            self.assertEqual(D(bought["gross_qty"]), GROSS)
            self.assertEqual(D(bought["net_qty"]), NET)
            self.assertEqual(D(bought["buy_fee_qty"]), GROSS - NET)
            self.assertEqual(bought["fee_source"], "paper_net_balance")
            self.assertEqual(loop.positions[PAIR]["qty"], NET)
            self.assertEqual(loop._exposure(), GROSS * PRICE)

            broker.available = D("0.000999")
            with self.assertRaisesRegex(CryptoPaperError, "crypto_exit_balance_reserved"):
                self.submit(loop, quote(broker.now, "1670"), "sell", GROSS)
            self.assertEqual(len(broker.orders), 1)
            self.assertFalse(loop.positions[PAIR].get("dust"))

            broker.available = NET - D("0.090166444")
            sold = self.submit(loop, quote(broker.now, "1670"), "sell", GROSS)
            self.assertEqual(broker.orders[-1]["qty"], "0.5")
            self.assertEqual(D(sold["sell_fee_usd"]), D("2.0875"))
            expected_basis = GROSS * PRICE * D("0.5") / NET
            expected_net = D("0.5") * D("1670") * D("0.9975") - expected_basis
            self.assertAlmostEqual(D(sold["allocated_cost_basis_usd"]), expected_basis)
            self.assertAlmostEqual(D(sold["pnl"]), expected_net)
            self.assertAlmostEqual(loop._risk_pnl(), expected_net)

            broker.available = broker.qty
            self.submit(loop, quote(broker.now, "1670"), "sell", GROSS)
            self.assertEqual(broker.orders[-1]["qty"], "0.090166")
            remain = NET - D("0.590166")
            self.assertEqual(loop.positions[PAIR]["qty"], remain)
            with self.assertRaisesRegex(CryptoPaperError, "crypto_exit_dust"):
                self.submit(loop, quote(broker.now, "1670"), "sell", GROSS)
            self.assertEqual(len(broker.orders), 3)
            self.assertEqual(loop._position_count(), 0)
            self.assertGreater(loop._exposure(), 0)
            [dust] = loop.journal.events(RUN_ID, event_type="crypto_paper_position_dust")
            self.assertEqual(D(dust["payload"]["broker_qty_available"]), remain)

            restored = CryptoPaperLoop(loop.config, clock=loop.clock, journal=loop.journal, transport=broker)
            self.assertEqual(restored.positions, loop.positions)
            self.assertEqual(restored._risk_pnl(), loop._risk_pnl())
            broker.now += timedelta(days=1)
            self.assertEqual(restored._risk_pnl(), 0)

    def test_terminal_partial_buy_uses_estimated_coin_fee_if_balance_is_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            loop, broker = self.make_loop(directory)
            broker.buy_fill = D("0.25")
            broker.report_position = False
            bought = self.submit(loop, quote(broker.now, "1690.10", "1690.20"), "buy", GROSS)
            self.assertEqual(bought["order_status"], "canceled")
            self.assertEqual(bought["fee_source"], "reviewed_taker_fee_estimate")
            self.assertEqual(loop.positions[PAIR]["qty"], D("0.249375"))
            self.assertEqual(loop._exposure(), D("422.55"))
            self.assertFalse(loop.pending)

    def test_net_bid_thresholds_in_protection_and_public_strategy(self):
        held = {"entry": D(100), "qty": D("0.9975"), "cost_basis_usd": D(100),
                "opened_at": SATURDAY.isoformat()}
        with tempfile.TemporaryDirectory() as directory:
            loop, _ = self.make_loop(directory)
            risk_cfg = loop._risk_cfg()
        at = SATURDAY + timedelta(minutes=1)
        # Gross mid is above the old stop. The executable bid is beyond the 1% net stop.
        stopped = quote(at, "99.40", "99.70")
        result = decide_crypto(stopped, [], held, risk_cfg=risk_cfg, exposure=D(100),
                               open_positions=1, realized_pnl=D(0), ranked=True)
        self.assertEqual(result["reason"], "stop_hit")
        self.assertLess(D(result["projected_net_return"]), D("-0.01"))
        self.assertGreater(position_stop_bid(held), stopped["bid"])
        self.assertIsNone(protection_decision(quote(at, "100.60"), held, now=at, time_and_profit=True))
        self.assertEqual(protection_decision(quote(at, "101.51"), held, now=at, time_and_profit=True)["reason"],
                         "take_profit_net")
        at = SATURDAY + timedelta(minutes=5)
        self.assertIsNone(protection_decision(quote(at, "100.49"), held, now=at, time_and_profit=True))
        self.assertEqual(protection_decision(quote(at, "100.51"), held, now=at, time_and_profit=True)["reason"],
                         "time_exit_net_nonnegative")
        at = SATURDAY + timedelta(minutes=15)
        self.assertEqual(protection_decision(quote(at, "100.49"), held, now=at, time_and_profit=True)["reason"],
                         "maximum_hold_exit")


if __name__ == "__main__":
    unittest.main()
