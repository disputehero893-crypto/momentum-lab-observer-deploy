"""Recovery isolates outside paper holdings through the final order adapter."""
from dataclasses import replace
from decimal import Decimal
import unittest
from urllib.parse import urlsplit

from momentum.crypto_paper_loop import CryptoPaperLoop
from momentum.resume import authorize_crypto_exits, crypto_exits_permitted
import test_crypto_orphan_recovery as recovery
from test_crypto_paper_autopilot import Transport, rising_watches, watch
from test_crypto_paper_execution import asset_read


class CryptoInventoryRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = recovery.OrphanCommandTests()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        cfg = replace(self.fixture.config, crypto_paper_execution_enabled=True,
                      crypto_watchlist=("BTC/USD", "ETH/USD", "SOL/USD"))
        self.config = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())

    def eth_balance(self, qty):
        self.fixture.broker_positions = [{"symbol": "ETHUSD", "asset_class": "crypto", "qty": qty, "qty_available": qty}]
        self.fixture.broker_assets = [{"symbol": "ETH/USD", "class": "crypto",
                                       "min_order_size": "0.01", "min_trade_increment": "0.001"}]

    def apply(self, **fields):
        preview = self.fixture.queue()
        report = self.fixture.process()
        self.assertEqual(report["outcome"], "preview")
        self.fixture.apply_from(preview, [], **fields)
        return report, self.fixture.process()

    def loop(self, transport):
        return CryptoPaperLoop(self.config, journal=self.fixture.journal,
                               clock=lambda: self.fixture.now, transport=transport)

    def test_excess_and_subminimum_dust_only_hold_their_own_pair(self):
        for qty, status, review in (("0.001", "broker_dust_ignored", False),
                                    ("0.010", "broker_excess_review_required", True)):
            with self.subTest(qty=qty):
                self.eth_balance(qty)
                _, result = self.apply()
                [row] = result["positions"]
                self.assertEqual(row["status"], status)
                self.assertEqual(result["remaining_review_required"], review)
                self.assertFalse(result["protective_exits_review_required"])
                self.assertEqual(result["orders_placed"], 0)
        self.fixture.journal.set_kill_switch(False, "test normal resume", request_id="normal-resume")
        transport = Transport()
        loop = self.loop(transport)
        self.assertEqual(loop.positions, {})
        for step in rising_watches(self.fixture.now):
            eth = {**step["rows"][0], "pair": "ETH/USD"}
            out = loop.cycle({"rows": [eth, *step["rows"]]})
        self.assertTrue(any(item.get("pair") == "ETH/USD" and item["reason"] == "crypto_inventory_review_required"
                            for item in out["decisions"]))
        self.assertEqual([row["payload"]["symbol"] for row in transport.calls], ["BTC/USD"])

    def test_attested_reserve_survives_new_preview_and_protects_broker_excess(self):
        self.fixture.held(qty="0.50", entry="100", stop_price="99")
        self.eth_balance("0.75")
        preview, applied = self.apply(ignore_broker_excess=["ETH/USD"])
        self.assertEqual(preview["positions"][0]["status"], "broker_excess_review_required")
        self.assertEqual(applied["positions"][0]["status"], "broker_excess_ignored")
        self.assertEqual(Decimal(applied["positions"][0]["quarantined_broker_qty"]), Decimal("0.25"))
        self.assertFalse(applied["remaining_review_required"])
        _, later = self.apply()
        self.assertEqual(later["positions"][0]["status"], "broker_excess_ignored")
        self.assertTrue(authorize_crypto_exits(self.fixture.journal, command_id="exit-permit", nonce="nonce",
                                               owner_id=recovery.OWNER, timestamp=self.fixture.now.isoformat()))
        self.assertTrue(crypto_exits_permitted(self.fixture.journal))
        transport = Transport()
        transport.market_price = "97"

        def reduced_balance(method, url, headers, payload):
            route = urlsplit(url)
            self.assertEqual(route.netloc, "paper-api.alpaca.markets")
            if route.path == "/v2/account":
                return {"id": recovery.ACCOUNT}
            if route.path == "/v2/positions/ETHUSD":
                return asset_read(method, url, qty="0.65", available="0.60")
            return transport(method, url, headers, payload)

        loop = self.loop(reduced_balance)
        out = loop.cycle(watch(self.fixture.now, "97", "97.02", pair="ETH/USD"))
        self.assertEqual(out["orders_submitted"], 1)
        [sell] = transport.calls
        self.assertEqual((sell["payload"]["symbol"], sell["payload"]["qty"]), ("ETH/USD", "0.35"))
        self.assertEqual(loop.positions["ETH/USD"]["qty"], Decimal("0.15"))
        self.assertTrue(self.fixture.journal.kill_switch()["enabled"])

    def test_confirmed_flat_apply_clears_a_previously_ignored_reserve(self):
        transport = Transport()
        cases = (
            ("0.001", {}, "broker_dust_ignored", False),
            ("0.50", {"ignore_broker_excess": ["ETH/USD"]}, "broker_excess_ignored", True),
        )
        for quantity, fields, status, explicit_flat in cases:
            with self.subTest(status=status):
                self.eth_balance(quantity)
                _, applied = self.apply(**fields)
                self.assertEqual(applied["positions"][0]["status"], status)
                self.assertEqual(self.loop(transport).inventory_restrictions["ETH/USD"], (status, Decimal(quantity)))

                if explicit_flat:
                    self.eth_balance("0")
                else:
                    self.fixture.broker_positions = []
                preview = self.fixture.queue()
                cleared = self.fixture.process()
                self.assertEqual(cleared["outcome"], "preview")
                self.assertFalse(cleared["remaining_review_required"])
                self.assertIn("ETH/USD", self.loop(transport).inventory_restrictions)

                self.fixture.apply_from(preview, [])
                applied = self.fixture.process()
                self.assertEqual(applied["outcome"], "applied")
                self.assertEqual([row["status"] for row in applied["positions"]], ["flat"] if explicit_flat else [])
                self.assertEqual(applied["orders_placed"], 0)
                self.assertNotIn("ETH/USD", self.loop(transport).inventory_restrictions)
                self.assertTrue(self.fixture.journal.kill_switch()["enabled"])

        self.fixture.journal.set_kill_switch(False, "test normal resume", request_id="normal-resume")
        loop = self.loop(transport)
        for step in rising_watches(self.fixture.now):
            loop.cycle({"rows": [{**step["rows"][0], "pair": "ETH/USD"}]})
        self.assertEqual([(row["payload"]["side"], row["payload"]["symbol"]) for row in transport.calls],
                         [("buy", "ETH/USD")])

    def test_excess_attestation_refuses_changed_quantities(self):
        self.eth_balance("0.50")
        preview = self.fixture.queue()
        self.assertEqual(self.fixture.process()["positions"][0]["status"], "broker_excess_review_required")
        self.eth_balance("0.49")
        self.fixture.apply_from(preview, [], ignore_broker_excess=["ETH/USD"])
        result = self.fixture.process()
        self.assertEqual(result["error"], "excess_evidence_changed_or_unresolved")
        self.assertTrue(result["protective_exits_review_required"])
        self.assertEqual(self.loop(Transport()).inventory_restrictions, {})
