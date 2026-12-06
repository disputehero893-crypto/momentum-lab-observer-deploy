"""Offline coverage of the hosted command, actual paper GET adapter and journal."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from momentum.alpaca import BrokerError
from momentum.crypto_orphans import RECONCILE_KIND, REPORT_EVENT, process_commands
from momentum.journal import Journal
from momentum.observation import ObservationWorker, ReadOnlyPaperClient
from momentum.publisher import Publisher
from momentum.resume import resume_refusal
from test_worker_observation import Fixture
from worker_fakes import armed_config


NOW = datetime(2026, 12, 5, 14, 0, tzinfo=timezone.utc)
OWNER, ACCOUNT = str(uuid4()), str(uuid4())
ETH_SELL, SOL_BUY, KNOWN, ACKED = ("mlab_" + str(n) * 20 for n in range(1, 5))


class OrphanCommandTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        config = replace(armed_config(temp.name), owner_user_id=OWNER,
                         supabase_url="https://paper-test.supabase.co", supabase_service_role_key="sb_secret_fixture")
        self.config = replace(config, paper_reviewed_config_hash=config.review_hash())
        self.journal = Journal(self.config.db_path)
        self.journal.append("paper-observation", "observation_account_bound",
                            {"account_id": ACCOUNT, "owner_user_id": OWNER, "environment": "paper"},
                            key="observation:account-binding")
        self.journal.set_kill_switch(True, "owner test", request_id="halt")
        self.now = NOW
        self.broker_positions, self.broker_open, self.broker_known = [], [], {}
        self.broker_history, self.broker_fills, self.broker_assets = {}, [], []
        self.broker_history_unfiltered = None
        self.history_queries, self.history_error, self.quote_reader = [], None, None
        self.broker_reads, self.cloud_calls, self.cloud_reports = [], [], []
        self.cloud_rows = []
        self.lookup_error = None
        self.on_lookup = lambda: None
        self.fail_patch = False
        self.publisher = Publisher(self.config, transport=self.cloud, clock=lambda: self.now)
        self.provider = ReadOnlyPaperClient(self.config, transport=self.broker, clock=lambda: self.now)

    def broker(self, method, url, headers, payload):
        parsed = urlsplit(url)
        self.assertEqual((method, parsed.netloc, payload), ("GET", "paper-api.alpaca.markets", None))
        self.broker_reads.append(parsed.path)
        if parsed.path == "/v2/positions":
            return deepcopy(self.broker_positions)
        if parsed.path == "/v2/orders":
            query = parse_qs(parsed.query)
            if query["status"] == ["open"]:
                return deepcopy(self.broker_open)
            self.assertEqual(query["status"], ["all"])
            self.assertEqual(query["direction"], ["asc"])
            self.assertEqual(query["asset_class"], ["crypto"])
            self.history_queries.append(query)
            if self.history_error is not None:
                raise BrokerError("private historical error", status=self.history_error)
            if "symbols" in query:
                symbol, = query["symbols"]
                rows = self.broker_history.get(symbol, []) if "/" in symbol else []
            elif self.broker_history_unfiltered is not None:
                rows = self.broker_history_unfiltered
            else:
                rows = sorted((row for orders in self.broker_history.values() for row in orders),
                              key=lambda row: row["submitted_at"])
            if "after_order_id" in query:
                self.assertNotIn("after", query)
                self.assertNotIn("until", query)
                cursor = query["after_order_id"][0]
                rows = rows[[row["id"] for row in rows].index(cursor) + 1:]
            else:
                self.assertIn("after", query)
                self.assertIn("until", query)
            return deepcopy(rows[:500])
        if parsed.path == "/v2/account/activities/FILL":
            query = parse_qs(parsed.query)
            self.assertNotIn("symbols", query)
            if "page_token" in query:
                cursor = query["page_token"][0]
                return deepcopy(self.broker_fills[[row["id"] for row in self.broker_fills].index(cursor) + 1:][:100])
            return deepcopy(self.broker_fills[:100])
        if parsed.path == "/v2/assets":
            return deepcopy(self.broker_assets)
        self.assertEqual(parsed.path, "/v2/orders:by_client_order_id")
        self.on_lookup()
        if self.lookup_error is not None:
            raise BrokerError("private upstream response", status=self.lookup_error)
        ident = parse_qs(parsed.query)["client_order_id"][0]
        if ident not in self.broker_known:
            raise BrokerError("private upstream response", status=404)
        return deepcopy(self.broker_known[ident])

    def cloud(self, method, url, headers, payload):
        params = parse_qs(urlsplit(url).query)
        self.assertEqual(params["owner_id"], ["eq." + OWNER])
        self.assertEqual(params["kind"], ["eq." + RECONCILE_KIND])
        self.assertEqual(params["status"], ["eq.queued"])
        self.cloud_calls.append(method)
        if method == "GET":
            return deepcopy([row for row in self.cloud_rows if row["status"] == "queued"][:1])
        self.assertEqual(method, "PATCH")
        if self.fail_patch:
            raise TimeoutError("private upstream error")
        row = next(row for row in self.cloud_rows if params["id"] == ["eq." + row["id"]])
        self.assertEqual(params["nonce"], ["eq." + row["nonce"]])
        row.update(deepcopy(payload))
        return [row]

    def queue(self, payload=None):
        self.now += timedelta(seconds=1)
        row = {"id": str(uuid4()), "owner_id": OWNER, "nonce": str(uuid4()), "kind": RECONCILE_KIND,
               "status": "queued", "created_at": self.now.isoformat(), "acknowledged_at": None,
               "error": None, "result": None, "request_payload": {} if payload is None else payload}
        self.cloud_rows.append(row)
        return row

    def process(self):
        return process_commands(self.publisher, self.journal, self.provider, self.config,
                                account_id=ACCOUNT, clock=lambda: self.now,
                                before_publish=self.cloud_reports.append, quote_reader=self.quote_reader)[0]

    def request(self, ident, pair, side, *, requested_at=NOW - timedelta(days=2)):
        self.journal.append("crypto-paper", "crypto_paper_order_requested", {
            "request": {"client_order_id": ident, "symbol": pair, "side": side},
        }, key="crypto-paper-request:" + ident, timestamp=requested_at.isoformat())

    def held(self, pair="ETH/USD", qty="0.5", **fields):
        self.journal.append("crypto-paper", "crypto_paper_position",
                            {"pair": pair, "qty": qty, "entry": "1680", "realized_pnl": "-1.25", **fields},
                            key="starting-position:" + pair)

    def apply_from(self, preview, ids, **fields):
        return self.queue({"dry_run": False, "preview_command_id": preview["id"],
                           "eligible_not_sent_ids": ids, **fields})

    def test_empty_preview_holds_all_404s_then_applies_confirmed_ids_and_flat_book(self):
        self.held()
        self.request(ETH_SELL, "ETH/USD", "sell")
        sol_attempts = [f"mlab_{index:020x}" for index in range(100, 124)]
        for ident in sol_attempts:
            self.request(ident, "SOL/USD", "buy")
        preview = self.queue()
        report = self.process()
        self.assertEqual("preview", report["outcome"])
        self.assertTrue(report["remaining_review_required"])
        self.assertEqual(report["remaining_order_count"], 25)
        self.assertEqual(report["pending_request_count"], 25)
        self.assertCountEqual([query.get("symbols") for query in self.history_queries], [["ETH/USD"], None, ["SOL/USD"]])
        self.assertEqual({row["status"] for row in report["orders"]}, {"eligible_not_sent"})
        self.assertEqual(report["positions"][0]["status"], "unresolved_request_preserved")
        self.assertEqual(preview["status"], "acknowledged")
        self.assertEqual(self.journal.events(event_type="crypto_paper_order_not_sent"), [])

        applied = self.apply_from(preview, [ETH_SELL, *sol_attempts])
        report = self.process()
        self.assertEqual("applied", report["outcome"])
        self.assertFalse(report["remaining_review_required"])
        self.assertEqual({row["status"] for row in report["orders"]}, {"marked_not_sent"})
        self.assertEqual(report["positions"][0]["status"], "reconciled_flat")
        self.assertEqual(applied["result"], report)
        self.assertEqual(len(self.journal.events(event_type="crypto_paper_order_not_sent")), 25)
        self.assertEqual(report["orders_placed"], 0)
        position = self.journal.latest("crypto_paper_position", "crypto-paper")["payload"]
        self.assertEqual((position["qty"], position["realized_pnl"], position["reason"]), ("0", "-1.25", "reconciled_flat"))
        self.assertTrue(report["realized_pnl_unknown"])
        self.assertTrue(position["realized_pnl_unknown"])
        self.assertEqual(len(self.journal.events(event_type="crypto_paper_realized_pnl_unknown")), 1)
        self.assertNotIn("fill", position)
        self.assertTrue(self.journal.kill_switch()["enabled"])
        self.assertNotIn(ACCOUNT, str(report))

    def test_known_order_and_local_ack_preserved_and_positive_holding_not_rewritten(self):
        self.held(qty="0.5")
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.request(KNOWN, "ADA/USD", "buy")
        self.request(ACKED, "SOL/USD", "buy")
        self.journal.append("crypto-paper", "crypto_paper_order_acknowledged", {"client_order_id": ACKED},
                            key="crypto-paper-ack:" + ACKED)
        self.broker_positions = [{"symbol": "ETHUSD", "asset_class": "crypto", "qty": "0.48", "side": "long"}]
        preview = self.queue()
        self.process()
        self.apply_from(preview, [ETH_SELL, KNOWN])
        self.broker_known[KNOWN] = {"symbol": "ADAUSD", "client_order_id": KNOWN, "side": "buy"}
        report = self.process()
        self.assertEqual({row["client_order_id"]: row["status"] for row in report["orders"]}, {
            ETH_SELL: "marked_not_sent", KNOWN: "broker_known_preserved", ACKED: "broker_acknowledged_unavailable",
        })
        self.assertTrue(report["remaining_review_required"])
        self.assertEqual(report["remaining_order_count"], 2)
        self.assertEqual(report["positions"][0]["status"], "position_mismatch_review_required")
        self.assertEqual(self.journal.latest("crypto_paper_position")["payload"]["qty"], "0.5")
        self.assertIsNone(self.journal.event_by_key("crypto-paper-not-sent:" + KNOWN))
        self.assertIsNone(self.journal.event_by_key("crypto-paper-not-sent:" + ACKED))

    def test_attested_fee_net_eth_adopts_with_same_cost_basis_and_predicts_stop(self):
        gross, price = Decimal("0.591645959"), Decimal("1690.20")
        net = "0.59075849"
        stamp = (NOW - timedelta(days=2, seconds=10)).isoformat()
        buy = {"symbol": "ETH/USD", "asset_class": "crypto", "id": "known-eth-buy",
               "submitted_at": stamp, "client_order_id": KNOWN}
        self.held(qty=str(gross), entry=str(price), stop_price="1673.30",
                  fill={"client_order_id": KNOWN, "broker_order_id": buy["id"], "side": "buy", "qty": str(gross)})
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.journal.append("crypto-paper", "crypto_paper_order_acknowledged", {"client_order_id": KNOWN, "order": buy},
                            key="crypto-paper-ack:" + KNOWN, timestamp=stamp)
        self.broker_history["ETH/USD"] = [buy]
        self.broker_fills = [{"activity_type": "FILL", "id": "known-eth-fill", "symbol": "ETH/USD", "side": "buy",
                              "order_id": buy["id"], "qty": str(gross), "transaction_time": stamp}]
        self.broker_positions = [{"symbol": "ETHUSD", "asset_class": "crypto", "qty": net, "qty_available": net}]
        self.broker_assets = [{"symbol": "ETH/USD", "class": "crypto", "min_trade_increment": "0.000000001"}]
        self.quote_reader = Mock()
        self.quote_reader.latest_quotes.side_effect = lambda pairs: {
            "quotes": {"ETH/USD": {"bp": "1669.50", "ap": "1670", "t": self.now.isoformat()}}}
        preview = self.queue()
        preview_report = self.process()
        order, = preview_report["orders"]
        self.assertEqual(order["status"], "eligible_not_sent")
        self.assertEqual(order["evidence"]["order_history_filter_checked_by"], "journal_acknowledged_order")
        self.assertEqual(order["evidence"]["pair_fills_in_scan"], 1)
        self.assertEqual(order["position_evidence"], "no_sell_evidenced_in_window_and_holding_within_fee_tolerance")
        self.assertEqual(self.journal.latest("crypto_paper_position", "crypto-paper")["payload"]["qty"], str(gross))

        self.apply_from(preview, [ETH_SELL], adopt_broker_qty=["ETH/USD"])
        applied = self.process()
        self.assertEqual(applied["positions"][0]["status"], "adopted_broker_qty")
        self.assertFalse(applied["remaining_review_required"])
        self.assertFalse(applied["realized_pnl_unknown"])
        protection, = applied["pending_protective_exits"]
        self.assertEqual((protection["pair"], protection["qty"], protection["reason"], protection["last_bid"]),
                         ("ETH/USD", net, "stop_hit", "1669.50"))
        self.assertGreaterEqual(Decimal(protection["stop"]), Decimal("1673.30"))
        position = self.journal.latest("crypto_paper_position", "crypto-paper")["payload"]
        self.assertEqual((position["qty"], position["entry"], position["realized_pnl"]), (net, str(price), "-1.25"))
        self.assertEqual(Decimal(position["cost_basis_usd"]), gross * price)
        self.assertEqual(Decimal(position["fee_adjustment"]["coin_qty"]), gross - Decimal(net))
        self.assertTrue(self.journal.kill_switch()["enabled"])
        self.assertEqual(applied["orders_placed"], 0)

    def test_adopt_rejects_excess_over_tolerance_and_changed_preview_quantity(self):
        self.held(qty="1")
        self.broker_assets = [{"symbol": "ETH/USD", "class": "crypto", "min_trade_increment": "0.000001"}]
        for qty, status, eligible in (("1.01", "broker_excess_review_required", False),
                                       ("0.99", "position_mismatch_review_required", False),
                                       ("0.9975", "position_mismatch_review_required", True)):
            with self.subTest(qty=qty):
                self.broker_positions = [{"symbol": "ETHUSD", "asset_class": "crypto", "qty": qty}]
                preview = self.queue()
                position, = self.process()["positions"]
                self.assertEqual(position["status"], status)
                self.assertEqual(bool(position["fee_adoption"]), eligible)
                if eligible:
                    self.broker_positions[0]["qty"] = "0.9974"
                self.apply_from(preview, [], adopt_broker_qty=["ETH/USD"])
                error = "adoption_evidence_changed_or_unresolved" if eligible else "adoption_requires_eligible_preview"
                self.assertEqual(self.process()["error"], error)
                self.assertEqual(self.journal.latest("crypto_paper_position")["payload"]["qty"], "1")

    def test_404_only_preserved_for_unavailable_or_unaccounted_history(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.history_error = 429
        preview = self.queue()
        order, = self.process()["orders"]
        self.assertEqual(order["status"], "missing_needs_confirmation")
        self.assertTrue(order["evidence"]["lookup_404"])
        self.assertEqual(order["evidence"]["status"], "paper_history_unavailable_or_incomplete")
        self.apply_from(preview, [ETH_SELL])
        self.assertEqual(self.process()["error"], "attested_ids_must_be_eligible_in_preview")

        self.history_error = None
        self.broker_fills = [{"activity_type": "FILL", "id": "unknown-fill", "symbol": "ETHUSD",
                              "side": "sell", "order_id": "unrecorded-order", "qty": "0.1",
                              "transaction_time": (NOW - timedelta(days=2)).isoformat()}]
        self.queue()
        status, = self.process()["orders"]
        self.assertEqual(status["evidence"]["status"], "unaccounted_broker_fill")
        self.assertIsNone(self.journal.event_by_key("crypto-paper-not-sent:" + ETH_SELL))

    def test_recent_or_missing_identity_order_is_not_eligible(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.request(SOL_BUY, "SOL/USD", "buy", requested_at=NOW - timedelta(hours=1))
        self.broker_history["ETH/USD"] = [{"symbol": "ETH/USD", "asset_class": "crypto", "id": "existing",
                                           "submitted_at": (NOW - timedelta(days=2)).isoformat()}]
        self.queue()
        by_id = {row["client_order_id"]: row for row in self.process()["orders"]}
        self.assertEqual(by_id[ETH_SELL]["evidence"]["status"], "historical_order_missing_client_id")
        self.assertEqual(by_id[SOL_BUY]["evidence"]["status"], "request_history_window_unavailable")

    def test_bad_fill_time_or_account_does_not_prove_history(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        for changes, reason in (({"transaction_time": "2026-12-03T14:00:00"}, "fill_execution_timestamp_unverified"),
                                ({"transaction_time": "2026-12-04T14:00:00.000000001Z"}, "fill_outside_ordered_window"),
                                ({"account_id": OWNER}, "incomplete_fill_pagination")):
            with self.subTest(reason=reason):
                self.broker_fills = [{"activity_type": "FILL", "id": "missing-time", "symbol": "ETHUSD",
                                      "quantity": "1", "transaction_time": (NOW - timedelta(days=2)).isoformat(),
                                      **changes}]
                self.queue()
                order, = self.process()["orders"]
                self.assertEqual(order["status"], "missing_needs_confirmation")
                self.assertEqual(order["evidence"]["status"], reason)

    def test_orders_paginate_by_id_with_same_timestamps_and_find_missing_lookup(self):
        stamp = (NOW - timedelta(days=2)).isoformat()
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.broker_history["ETH/USD"] = [
            {"symbol": "ETH/USD", "asset_class": "crypto", "id": f"order-{index}",
             "submitted_at": stamp, "client_order_id": f"ordinary-{index}" if index < 500 else ETH_SELL}
            for index in range(501)]
        self.queue()
        order, = self.process()["orders"]
        self.assertEqual(order["status"], "missing_needs_confirmation")
        self.assertEqual(order["evidence"]["status"], "matching_historical_order")
        self.assertEqual(self.history_queries[1]["after_order_id"], ["order-499"])

    def test_acknowledged_order_must_be_in_filtered_history(self):
        requested_at = NOW - timedelta(days=2)
        stamp = (requested_at + timedelta(seconds=1)).isoformat()
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.request(KNOWN, "ETH/USD", "buy")
        known_order = {"symbol": "ETH/USD", "asset_class": "crypto", "id": "known-order",
                       "submitted_at": stamp, "client_order_id": KNOWN}
        legacy_ack = {key: value for key, value in known_order.items() if key != "submitted_at"}
        self.journal.append("crypto-paper", "crypto_paper_order_acknowledged",
                            {"client_order_id": KNOWN, "order": legacy_ack},
                            key="crypto-paper-ack:" + KNOWN, timestamp=stamp)
        self.queue()
        missing = next(row for row in self.process()["orders"] if row["client_order_id"] == ETH_SELL)
        self.assertEqual(missing["status"], "missing_needs_confirmation")
        self.assertEqual(missing["evidence"]["status"], "order_history_filter_unverified")
        self.assertEqual([query.get("symbols") for query in self.history_queries], [["ETH/USD"]])

        self.broker_history["ETH/USD"] = [{**known_order, "id": "wrong-order"}]
        self.queue()
        mismatch = next(row for row in self.process()["orders"] if row["client_order_id"] == ETH_SELL)
        self.assertEqual(mismatch["evidence"]["status"], "order_history_filter_unverified")

        self.broker_history["ETH/USD"] = [known_order]
        self.queue()
        verified = next(row for row in self.process()["orders"] if row["client_order_id"] == ETH_SELL)
        self.assertEqual(verified["status"], "eligible_not_sent")
        self.assertEqual(verified["evidence"]["order_history_filter_checked_by"], "journal_acknowledged_order")

    def test_without_local_control_silent_filter_omission_is_ineligible(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.broker_history_unfiltered = [{
            "symbol": "ETH/USD", "asset_class": "crypto", "id": "undetected-order",
            "submitted_at": (NOW - timedelta(days=2)).isoformat(), "client_order_id": ETH_SELL,
        }]
        preview = self.queue()
        omitted, = self.process()["orders"]
        self.assertEqual(omitted["status"], "missing_needs_confirmation")
        self.assertEqual(omitted["evidence"]["status"], "order_history_filter_unverified")
        self.assertEqual([query.get("symbols") for query in self.history_queries], [["ETH/USD"], None])
        self.apply_from(preview, [ETH_SELL])
        self.assertEqual(self.process()["error"], "attested_ids_must_be_eligible_in_preview")
        self.assertIsNone(self.journal.event_by_key("crypto-paper-not-sent:" + ETH_SELL))

    def test_paper_history_requires_encoded_slash_to_match_unfiltered_control(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.broker_history["ETH/USD"] = [{
            "symbol": "ETH/USD", "asset_class": "crypto", "id": "eth-buy",
            "submitted_at": (NOW - timedelta(days=2)).isoformat(), "client_order_id": KNOWN,
        }]
        request = self.provider._request

        def slashless_request(method, path, *, params=None, **kwargs):
            if path == "/v2/orders" and params and "symbols" in params:
                params = {**params, "symbols": params["symbols"].replace("/", "")}
            return request(method, path, params=params, **kwargs)

        self.queue()
        with patch.object(self.provider, "_request", side_effect=slashless_request):
            missing, = self.process()["orders"]
        self.assertEqual(missing["status"], "missing_needs_confirmation")
        self.assertEqual(missing["evidence"]["status"], "order_history_filter_unverified")
        self.assertEqual([query.get("symbols") for query in self.history_queries], [["ETHUSD"], None])

        self.history_queries.clear()
        self.queue()
        with patch.object(self.provider, "_transport", wraps=self.broker) as requests:
            verified, = self.process()["orders"]
        self.assertEqual(verified["status"], "eligible_not_sent")
        self.assertEqual(verified["evidence"]["order_history_filter_checked_by"], "unfiltered_crypto_order_history")
        self.assertEqual(verified["evidence"]["orders_in_window"], 1)
        self.assertEqual([query.get("symbols") for query in self.history_queries], [["ETH/USD"], None])
        self.assertTrue(any("symbols=ETH%2FUSD" in urlsplit(call.args[1]).query for call in requests.call_args_list))

    def test_without_local_control_incomplete_unfiltered_history_is_ineligible(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        stamp = (NOW - timedelta(days=2)).isoformat()
        self.broker_history_unfiltered = [
            {"symbol": "SOL/USD", "asset_class": "crypto", "id": f"sol-order-{index}",
             "submitted_at": stamp, "client_order_id": f"ordinary-{index}"}
            for index in range(501)]
        self.queue()
        with patch("momentum.crypto_orphan_evidence.MAX_HISTORY_PAGES", 1):
            order, = self.process()["orders"]
        self.assertEqual(order["status"], "missing_needs_confirmation")
        self.assertEqual(order["evidence"]["status"], "order_history_filter_unverified")

    def test_known_partial_fills_accounted_by_durable_gross_quantity(self):
        broker_id = "known-order"
        stamp = (NOW - timedelta(days=2)).isoformat()
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.held(qty="0.99", fill={"client_order_id": KNOWN, "broker_order_id": broker_id,
                                     "pair": "ETH/USD", "side": "buy", "qty": "0.99", "gross_qty": "1"})
        self.broker_fills = [{"activity_type": "FILL", "id": f"fill-{index}", "symbol": "ETHUSD",
                              "side": "buy", "order_id": broker_id, "qty": str(qty), "transaction_time": stamp}
                             for index, qty in enumerate(("0.4", "0.6"))]
        self.broker_history["ETH/USD"] = [{"symbol": "ETHUSD", "asset_class": "crypto", "id": broker_id,
                                           "submitted_at": stamp, "client_order_id": KNOWN}]
        self.queue()
        order, = self.process()["orders"]
        self.assertEqual(order["status"], "eligible_not_sent")
        self.assertEqual(order["evidence"]["pair_fills_in_scan"], 2)

    def test_any_open_crypto_order_refuses_before_lookups(self):
        self.broker_open = [{"symbol": "ETH/USDT", "asset_class": "crypto"}]
        self.request(ETH_SELL, "ETH/USD", "sell")
        row = self.queue()
        self.assertEqual(self.process()["error"], "open_broker_crypto_orders")
        self.assertEqual(row["status"], "failed")
        self.assertEqual(self.broker_reads, ["/v2/orders"])

    def test_non_404_refuses_without_leaking_response(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.lookup_error = 503
        self.queue()
        report = self.process()
        self.assertEqual(report["error"], "reconciliation_unavailable")
        self.assertNotIn("private", str(report))
        self.assertEqual(self.journal.events(event_type="crypto_paper_order_not_sent"), [])

    def test_empty_success_lookup_is_not_a_missing_order(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        self.broker_known[ETH_SELL] = None
        self.queue()
        report = self.process()
        self.assertEqual(report["error"], "reconciliation_unavailable")
        self.assertIsNone(self.journal.event_by_key("crypto-paper-not-sent:" + ETH_SELL))

    def test_cannot_apply_without_same_halt_recent_preview_or_attest_other_ids(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        preview = self.queue()
        self.process()
        self.apply_from(preview, [SOL_BUY])
        self.assertEqual(self.process()["error"], "attested_ids_must_be_eligible_in_preview")
        self.journal.set_kill_switch(True, "new owner halt", request_id="halt2")
        self.apply_from(preview, [ETH_SELL])
        self.assertEqual(self.process()["error"], "fresh_same_account_preview_required")

    def test_latch_change_mid_plan_rolls_back_every_correction(self):
        self.held()
        self.request(ETH_SELL, "ETH/USD", "sell")
        preview = self.queue()
        self.process()
        self.apply_from(preview, [ETH_SELL])
        self.on_lookup = lambda: self.journal.set_kill_switch(True, "owner emergency", flatten=True, request_id="emergency")
        self.assertEqual(self.process()["error"], "paper_halt_changed_during_reconciliation")
        self.assertEqual(self.journal.events(event_type="crypto_paper_order_not_sent"), [])
        self.assertEqual(self.journal.latest("crypto_paper_position")["payload"]["qty"], "0.5")
        self.assertTrue(self.journal.kill_switch()["flatten_requested"])

    def test_broker_state_changes_mid_plan_refuses_without_correction(self):
        self.request(SOL_BUY, "SOL/USD", "buy")
        preview = self.queue()
        self.process()
        self.apply_from(preview, [SOL_BUY])
        self.on_lookup = lambda: self.broker_positions.append({"symbol": "SOLUSD", "asset_class": "crypto", "qty": "1"})
        self.assertEqual(self.process()["error"], "broker_inventory_changed_or_stale")
        self.assertIsNone(self.journal.event_by_key("crypto-paper-not-sent:" + SOL_BUY))

    def test_lost_ack_replays_after_restart_without_repeating_broker_or_journal_actions(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        preview = self.queue()
        self.process()
        applied = self.apply_from(preview, [ETH_SELL])
        self.fail_patch = True
        self.assertEqual(self.process()["outcome"], "reconcile_channel_unavailable")
        receipt = self.journal.latest(REPORT_EVENT, "control")["payload"]["report"]
        self.assertEqual(receipt["outcome"], "applied")
        self.journal = Journal(self.journal.path)
        reads = len(self.broker_reads)
        self.fail_patch = False
        self.assertEqual(self.process(), receipt)
        self.assertEqual(len(self.broker_reads), reads)
        self.assertEqual(len(self.journal.events(event_type="crypto_paper_order_not_sent")), 1)
        self.assertEqual(applied["status"], "acknowledged")

    def test_old_resume_refused_fresh_resume_allowed(self):
        preview = self.queue()
        self.process()
        self.assertEqual(resume_refusal(self.config, self.journal, broker_verified=True, halt_seen=False,
                                       created_at=datetime.fromisoformat(preview["created_at"]), now=self.now),
                         "superseded_by_crypto_reconciliation")
        intervening_resume = self.now + timedelta(milliseconds=500)
        self.queue({"dry_run": "invalid"})
        self.assertEqual(self.process()["outcome"], "refused")
        self.assertEqual(resume_refusal(self.config, self.journal, broker_verified=True, halt_seen=False,
                                       created_at=intervening_resume, now=self.now),
                         "superseded_by_crypto_reconciliation")
        future = self.now + timedelta(seconds=1)
        self.assertIsNone(resume_refusal(self.config, self.journal, broker_verified=True, halt_seen=False,
                                         created_at=future, now=future))

    def test_worker_hook_publishes_durable_applied_report_and_invalidates_book(self):
        self.request(ETH_SELL, "ETH/USD", "sell")
        preview = self.queue()
        self.process()
        applied = self.apply_from(preview, [ETH_SELL])
        worker = object.__new__(ObservationWorker)
        worker.publisher, worker.journal, worker.provider, worker.config = (
            self.publisher, self.journal, self.provider, self.config)
        worker.clock = lambda: self.now
        worker._crypto_paper_loop = object()
        events = []
        class Logger:
            def append_event(self, **event):
                events.append(event)
                return True
        worker.paper_run_logger = Logger()
        account = {"id": ACCOUNT, "buying_power": "100", "equity": "100", "status": "ACTIVE",
                   "trading_blocked": False, "account_blocked": False}
        bad_account = dict(account, paper=False)
        self.assertEqual(worker._crypto_orphan_commands(bad_account, ACCOUNT)[0]["outcome"],
                         "reconcile_paper_account_unverified")
        self.assertIsNotNone(worker._crypto_paper_loop)
        worker.paper_run_logger = type("DisabledLogger", (), {"append_event": lambda self, **event: False})()
        self.assertEqual(worker._crypto_orphan_commands(account, ACCOUNT)[0]["publication"], "pending")
        self.assertEqual(applied["status"], "queued")
        worker.paper_run_logger = Logger()
        reads = len(self.broker_reads)
        report = worker._crypto_orphan_commands(account, ACCOUNT)[0]
        self.assertEqual(report["outcome"], "applied")
        self.assertEqual(applied["status"], "acknowledged")
        self.assertEqual(len(self.broker_reads), reads)
        self.assertIsNone(worker._crypto_paper_loop)
        self.assertEqual(events[0]["kind"], "crypto_reconciliation")
        self.assertEqual(events[0]["payload"]["report"], report)
        self.assertTrue(self.journal.kill_switch()["enabled"])

    def test_recovery_cycle_cannot_execute_stock_crypto_or_resume_even_if_latch_changes(self):
        with TemporaryDirectory() as directory:
            fixture = Fixture(directory, armed=True)
            with fixture.worker(stock_execution=True) as worker:
                self.assertFalse(worker.journal.kill_switch()["enabled"])
                worker._crypto_orphan_commands = Mock(return_value=[{"outcome": "preview"}])
                worker._maybe_crypto_paper = Mock()
                worker._resumes = Mock()
                with patch("momentum.paper_runtime.evaluate_paper_gates") as gates:
                    result = worker.cycle()
                gates.assert_not_called()
                worker._maybe_crypto_paper.assert_not_called()
                worker._resumes.assert_not_called()
                self.assertIsNone(result["error_code"])
                self.assertFalse(result["session"]["execute_requested"])
                self.assertEqual(result["execution_reason"], "crypto_reconciliation_in_progress")


if __name__ == "__main__":
    unittest.main()
