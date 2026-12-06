"""PAPER_PRACTICE_MODE=continuous: automatic paper entry blocks removed; kill switch, live locks, exits kept."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlsplit
import tempfile
import unittest

from momentum.config import Config, ConfigError
from momentum.crypto_paper_loop import CryptoPaperLoop
from momentum.crypto_paper_strategy import decide_crypto
from momentum.journal import Journal
from momentum.risk import RiskConfig
from test_crypto_paper_autopilot import NOW, PAIR, Transport, ready, rising_watches, watch


class AccountTransport(Transport):
    buying_power = "50000"

    def __call__(self, method, url, headers, payload):
        if method == "GET" and urlsplit(url).path == "/v2/account":
            return {"status": "ACTIVE", "currency": "USD", "equity": "99000", "cash": self.buying_power,
                    "buying_power": self.buying_power, "non_marginable_buying_power": self.buying_power,
                    "crypto_status": "ACTIVE", "trading_blocked": False, "account_blocked": False}
        return super().__call__(method, url, headers, payload)


def practice(directory, **changes):
    cfg = ready(directory, paper_practice_mode="continuous", **changes)
    return replace(cfg, paper_reviewed_config_hash=cfg.review_hash())


def buys(transport):
    return [c for c in transport.calls if c["method"] == "POST" and c["payload"]["side"] == "buy"]


class ConfigTests(unittest.TestCase):
    def env(self, **extra):
        return {"MOMENTUM_MODE": "paper", "PAPER_TRADING_ENABLED": "true", "ALPACA_API_KEY": "k",
                "ALPACA_SECRET_KEY": "s", **extra}

    def test_default_off_keeps_reviewed_hash(self):
        base = Config.from_env(self.env())
        self.assertEqual(base.paper_practice_mode, "off")
        self.assertFalse(base.paper_practice)
        self.assertEqual(base.review_hash(), Config.from_env(self.env(PAPER_PRACTICE_MODE="off")).review_hash())

    def test_flag_and_notional_change_the_reviewed_hash(self):
        on = Config.from_env(self.env(PAPER_PRACTICE_MODE="continuous"))
        self.assertTrue(on.paper_practice)
        self.assertNotEqual(on.review_hash(), Config.from_env(self.env()).review_hash())
        other = Config.from_env(self.env(PAPER_PRACTICE_MODE="continuous", PAPER_PRACTICE_TRADE_NOTIONAL_USD="500"))
        self.assertNotEqual(on.review_hash(), other.review_hash())

    def test_flag_refused_outside_paper(self):
        with self.assertRaises(ConfigError):
            Config.from_env(self.env(PAPER_PRACTICE_MODE="continuous", PAPER_TRADING_ENABLED="false"))
        with self.assertRaises(ConfigError):
            Config.from_env({**self.env(PAPER_PRACTICE_MODE="continuous"), "MOMENTUM_MODE": "demo"})
        with self.assertRaises(ConfigError):
            Config.from_env(self.env(MOMENTUM_MODE="live", PAPER_PRACTICE_MODE="continuous"))
        with self.assertRaises(ConfigError):
            Config.from_env(self.env(PAPER_PRACTICE_MODE="yolo"))
        for bad in ("0", "-5", "100001", "abc"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                Config.from_env(self.env(PAPER_PRACTICE_MODE="continuous", PAPER_PRACTICE_TRADE_NOTIONAL_USD=bad))


class StrategyTests(unittest.TestCase):
    def quote(self, age_ms=200):
        return {"pair": PAIR, "bid": Decimal("100.80"), "ask": Decimal("100.82"), "mid": Decimal("100.81"),
                "source_at": NOW - timedelta(milliseconds=age_ms), "age_ms": age_ms}

    def decide(self, practice, **kw):
        args = dict(risk_cfg=RiskConfig(), exposure=Decimal("0"), open_positions=0, realized_pnl=Decimal("0"))
        args.update(kw)
        return decide_crypto(self.quote(kw.pop("age_ms", 200)) if "age_ms" not in kw else self.quote(kw["age_ms"]),
                             [Decimal("100.01"), Decimal("100.31"), Decimal("100.61")], None,
                             practice_notional=Decimal("1000") if practice else None,
                             **{k: v for k, v in args.items() if k != "age_ms"})

    def test_former_holds_proceed_in_practice_and_hold_when_off(self):
        cases = {"daily_loss_limit": dict(realized_pnl=Decimal("-500")),
                 "position_limit": dict(open_positions=9),
                 "stale_quote": dict(age_ms=600_000)}
        for reason, kw in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(self.decide(False, **kw)["reason"], reason)
                self.assertEqual(self.decide(True, **kw)["action"], "buy")

    def test_practice_sizes_to_notional_above_the_25_dollar_risk_cap(self):
        off = self.decide(False, exposure=Decimal("5000"))
        self.assertNotEqual(off["action"], "buy")
        on = self.decide(True, exposure=Decimal("5000"))
        self.assertEqual(on["action"], "buy")
        self.assertEqual(on["order"]["qty"], format((Decimal("1000") / Decimal("100.82")).quantize(Decimal("0.000000001"), rounding="ROUND_DOWN"), "f"))
        small = decide_crypto(self.quote(), [Decimal("100.01"), Decimal("100.31"), Decimal("100.61")], None,
                              risk_cfg=RiskConfig(), exposure=Decimal(0), open_positions=0, realized_pnl=Decimal(0),
                              practice_notional=Decimal("1000"), buying_power=Decimal("200"))
        self.assertLessEqual(Decimal(small["order"]["qty"]) * Decimal("100.82"), Decimal("200"))


class LoopTests(unittest.TestCase):
    def run_loop(self, directory, *, practice_on, setup=None, transport=None):
        cfg = practice(directory) if practice_on else ready(directory)
        transport = transport or AccountTransport()
        journal = Journal(cfg.db_path)
        loop = CryptoPaperLoop(cfg, journal=journal, clock=lambda: NOW, transport=transport)
        if setup:
            setup(loop, journal)
        summary = None
        for item in rising_watches():
            summary = loop.cycle(item)
        return summary, transport, loop

    def test_each_former_entry_block_present_still_buys_in_practice(self):
        blocks = {
            "daily_loss": lambda loop, j: setattr(loop, "realized", Decimal("-500")),
            "unknown_pnl": lambda loop, j: setattr(loop, "realized_pnl_unknown", True),
            "loss_debit_day": lambda loop, j: loop.loss_debits_by_day.update({NOW.date(): Decimal("207.04")}),
            "pair_restriction": lambda loop, j: loop.inventory_restrictions.update({PAIR: ("broker_dust_ignored", Decimal("0.0001"))}),
            "retry_wait": lambda loop, j: loop.retry_after.update({PAIR: NOW + timedelta(hours=1)}),
        }
        for name, setup in blocks.items():
            with self.subTest(block=name):
                with tempfile.TemporaryDirectory() as d:
                    off, t_off, _ = self.run_loop(d, practice_on=False, setup=setup)
                    self.assertEqual(buys(t_off), [], name)
                with tempfile.TemporaryDirectory() as d:
                    on, t_on, _ = self.run_loop(d, practice_on=True, setup=setup)
                    self.assertEqual(len(buys(t_on)), 1, (name, on["decisions"]))

    def test_stale_watch_rows_still_price_and_buy_in_practice(self):
        stale = [watch(NOW, b, a, age_ms=age) for b, a, age in (("100", "100.02", 40000), ("100.30", "100.32", 35000),
                                                               ("100.60", "100.62", 30000), ("100.80", "100.82", 25000))]
        for on in (False, True):
            with self.subTest(practice=on), tempfile.TemporaryDirectory() as d:
                cfg = practice(d) if on else ready(d)
                transport = AccountTransport()
                loop = CryptoPaperLoop(cfg, journal=Journal(cfg.db_path), clock=lambda: NOW, transport=transport)
                for item in stale:
                    loop.cycle(item)
                self.assertEqual(len(buys(transport)), 1 if on else 0)

    def test_practice_buy_is_sized_to_notional_not_25_dollar_risk(self):
        with tempfile.TemporaryDirectory() as d:
            _, transport, _ = self.run_loop(d, practice_on=True)
            order = buys(transport)[0]["payload"]
            notional = Decimal(order["qty"]) * Decimal(order["limit_price"])
            self.assertGreater(notional, Decimal("900"))
            self.assertLessEqual(notional, Decimal("1000"))
        # With an open $5,000 book, the old $1,000 notional cap blocks; practice still buys.
        heavy = lambda loop, j: loop.positions.update({"ETH/USD": {"qty": Decimal("5"), "entry": Decimal("1000"),
                                                                    "cost_basis_usd": Decimal("5000")}})
        with tempfile.TemporaryDirectory() as d:
            _, transport, _ = self.run_loop(d, practice_on=False, setup=heavy)
            self.assertEqual(buys(transport), [])
        with tempfile.TemporaryDirectory() as d:
            _, transport, _ = self.run_loop(d, practice_on=True, setup=heavy)
            self.assertEqual(len(buys(transport)), 1)

    def test_buying_power_still_bounds_practice_size(self):
        with tempfile.TemporaryDirectory() as d:
            transport = AccountTransport()
            transport.buying_power = "300"
            _, transport, _ = self.run_loop(d, practice_on=True, transport=transport)
            order = buys(transport)[0]["payload"]
            self.assertLessEqual(Decimal(order["qty"]) * Decimal(order["limit_price"]), Decimal("300"))

    def test_kill_switch_still_stops_practice_entries(self):
        with tempfile.TemporaryDirectory() as d:
            summary, transport, _ = self.run_loop(
                d, practice_on=True,
                setup=lambda loop, j: j.set_kill_switch(True, "operator_halt", request_id="halt-practice"))
            self.assertEqual(buys(transport), [])
            self.assertEqual(summary["skipped"], "kill_switch")

    def test_paper_lock_still_blocks_practice(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = practice(d)
            with self.assertRaises(ConfigError):
                replace(cfg, paper_enabled=False)
            for broken in (replace(cfg, paper_reviewed_config_hash="0" * 64),):
                transport = AccountTransport()
                loop = CryptoPaperLoop(broken, journal=Journal(broken.db_path), clock=lambda: NOW, transport=transport)
                summary = loop.cycle(rising_watches()[-1])
                self.assertEqual(transport.calls, [])
                self.assertEqual(summary["skipped"], "paper_lock")

    def test_exit_is_not_blocked_by_stale_quote_or_restriction_in_practice(self):
        with tempfile.TemporaryDirectory() as d:
            _, transport, loop = self.run_loop(d, practice_on=True)
            self.assertIn(PAIR, loop.positions)
            loop.inventory_restrictions[PAIR] = ("position_mismatch_review_required", Decimal(0))
            loop.retry_after[PAIR] = NOW + timedelta(hours=1)
            crash = watch(NOW + timedelta(seconds=1), "90", "90.02", age_ms=60000)
            loop.clock = lambda: NOW + timedelta(seconds=1)
            summary = loop.cycle(crash)
            sells = [c for c in transport.calls if c["method"] == "POST" and c["payload"]["side"] == "sell"]
            self.assertEqual(len(sells), 1, summary["decisions"])

    def test_orders_only_target_the_paper_host(self):
        with tempfile.TemporaryDirectory() as d:
            _, transport, _ = self.run_loop(d, practice_on=True)
            self.assertTrue(transport.calls)
            self.assertTrue(all(urlsplit(c["url"]).hostname == "paper-api.alpaca.markets" for c in transport.calls))


if __name__ == "__main__":
    unittest.main()
