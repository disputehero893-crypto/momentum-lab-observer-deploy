"""More offline edge cases for the paper-only Alpaca adapter (momentum.alpaca).

Paper only: every request goes to an in-memory fake transport (FakeVenue or a
Recorder). Nothing opens a socket, credentials are the synthetic FAKE-KEY pair,
and the order-path tests assert that no POST/PATCH/DELETE leaves the adapter
unless the test is explicitly about the fake PATCH answer.
"""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
import tempfile
import unittest
from unittest.mock import patch

from momentum import alpaca
from momentum.alpaca import BrokerError, PaperClient, PaperDisabled, fill_report
from momentum.config import Config
from momentum.day_trade_session import DayTradeScope
from momentum.journal import Journal
from momentum.risk import RiskConfig
from momentum.small_cap_candle_patterns_iex_v1 import PROFILE_ID as DAY_TRADE_PROFILE
from test_alpaca_adapter_coverage import Recorder, approved
from worker_fakes import FakeVenue, armed_config

ORDER_UUID = "0f8f1c2e-1111-4222-8333-944455556666"


def mutations(calls):
    return [c for c in calls if c["method"] in {"POST", "PATCH", "DELETE"}]


class FillReportTests(unittest.TestCase):
    def test_non_dict_and_unusable_amounts_stay_unknown(self):
        self.assertEqual(fill_report(None), {"filled_qty": None, "filled_avg_price": None})
        self.assertEqual(fill_report(["filled_qty", "1"]), {"filled_qty": None, "filled_avg_price": None})
        for bad in ("abc", "NaN", "Infinity", "-Infinity", "", None, object()):
            with self.subTest(bad=bad):
                self.assertEqual(fill_report({"filled_qty": bad, "filled_avg_price": bad}),
                                 {"filled_qty": None, "filled_avg_price": None})
        self.assertEqual(fill_report({"filled_qty": "0"}), {"filled_qty": "0", "filled_avg_price": None})
        self.assertEqual(fill_report({"filled_qty": 3, "filled_avg_price": "9.81"}),
                         {"filled_qty": "3", "filled_avg_price": "9.81"})


class ReadRouteTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = armed_config(self.tmp.name)

    def test_unsupported_trading_method_is_refused_before_transport(self):
        transport = Recorder({})
        with self.assertRaisesRegex(BrokerError, "Unsupported paper API method"):
            PaperClient(self.cfg, transport=transport)._request("PUT", "/v2/orders")
        self.assertEqual(transport.calls, [])

    def test_https_trading_host_other_than_paper_is_refused_even_if_the_url_check_is_bypassed(self):
        # Defense in depth: force a live-looking https origin past assert_paper_broker_url.
        transport = Recorder({})
        with patch.object(alpaca, "PAPER_API_HOST", "https://api.alpaca.markets"), \
                patch.object(alpaca, "assert_paper_broker_url", lambda url: url):
            with self.assertRaisesRegex(PaperDisabled, "live_broker_url_refused"):
                PaperClient(self.cfg, transport=transport).account()
        self.assertEqual(transport.calls, [])

    def test_stock_asset_symbol_validation(self):
        transport = Recorder({"symbol": "DEMO-A", "tradable": True})
        client = PaperClient(self.cfg, transport=transport)
        for bad in ("", "bad symbol!", None, 7, "AAPL/../x"):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "Invalid symbol"):
                client.stock_asset(bad)
        self.assertEqual(transport.calls, [])
        self.assertEqual(client.stock_asset("DEMO-A")["tradable"], True)
        self.assertTrue(transport.calls[0][1].startswith("https://paper-api.alpaca.markets/v2/assets/DEMO-A"))

    def test_historical_crypto_order_page_validation(self):
        transport = Recorder([{"id": "o1"}])
        client = PaperClient(self.cfg, transport=transport)
        for pair in ("BTCUSD", "btc/usd", "BTC/EUR", "", 5):
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, "Validated USD crypto pair"):
                client.historical_crypto_order_page(pair, after_order_id="abc")
        for kwargs in ({"after_order_id": "bad cursor!"}, {"after_order_id": 5},
                       {"after_order_id": "abc", "after": "2026-12-05T00:00:00Z"},
                       {"after_order_id": "abc", "until": "2026-12-05T00:00:00Z"}):
            with self.subTest(kwargs=kwargs), self.assertRaisesRegex(ValueError, "Invalid recovery order cursor"):
                client.historical_crypto_order_page("BTC/USD", **kwargs)
        self.assertEqual(transport.calls, [])
        self.assertEqual(client.historical_crypto_order_page("BTC/USD", after_order_id="abc-1"), [{"id": "o1"}])
        method, url, payload = transport.calls[0]
        self.assertEqual((method, payload), ("GET", None))
        self.assertIn("symbols=BTC%2FUSD", url)
        self.assertIn("after_order_id=abc-1", url)
        for bad in ({"id": "o1"}, [{"id": "o1"}, "row"], [{}] * 501, None):
            with self.subTest(response=type(bad).__name__):
                with self.assertRaisesRegex(BrokerError, "Invalid historical paper orders response"):
                    PaperClient(self.cfg, transport=Recorder(bad)).historical_crypto_order_page(
                        None, after_order_id="abc")

    def test_activity_order_identity_validates_caches_and_bounds(self):
        order = {"id": ORDER_UUID, "asset_class": "us_equity", "symbol": "DEMO-A", "side": "buy",
                 "qty": "1", "limit_price": "9.82"}
        transport = Recorder(order)
        client = PaperClient(self.cfg, transport=transport)
        for bad in (None, "short", "z" * 36, ORDER_UUID + "0"):
            with self.subTest(bad=bad):
                self.assertIsNone(client.activity_order_identity(bad))
        self.assertEqual(transport.calls, [])
        identity = client.activity_order_identity(ORDER_UUID)
        self.assertEqual(identity, {"id": ORDER_UUID, "asset_class": "us_equity", "symbol": "DEMO-A", "side": "buy"})
        identity["symbol"] = "MUTATED"
        self.assertEqual(client.activity_order_identity(ORDER_UUID)["symbol"], "DEMO-A")
        self.assertEqual(len(transport.calls), 1)  # cached, copy returned
        # A response for another id (or a non-object) is not trusted or cached.
        other = "1f8f1c2e-1111-4222-8333-944455556666"
        for response in ({"id": ORDER_UUID}, ["row"], None):
            with self.subTest(response=response):
                self.assertIsNone(PaperClient(self.cfg, transport=Recorder(response)).activity_order_identity(other))
        # The cache is bounded: the oldest entry is evicted at 10000.
        client._activity_order_identities = {"%036d" % i: {"id": "%036d" % i} for i in range(10000)}
        client._activity_order_identities.pop(ORDER_UUID, None)
        client.activity_order_identity(ORDER_UUID)
        self.assertEqual(len(client._activity_order_identities), 10000)
        self.assertNotIn("%036d" % 0, client._activity_order_identities)
        self.assertIn(ORDER_UUID, client._activity_order_identities)

    def test_pinned_open_orders_and_identity_regex_quirks(self):
        # PINNED, not fixed (read-only routes): open_orders() only len()-checks the
        # response, so None raises a bare TypeError (not BrokerError) and a dict is
        # returned as-is; the entry-slot screen then fails closed on the non-list.
        with self.assertRaises(TypeError):
            PaperClient(self.cfg, transport=Recorder(None)).open_orders()
        self.assertEqual(PaperClient(self.cfg, transport=Recorder({"a": 1})).open_orders(), {"a": 1})
        # PINNED: the order-id pattern is [0-9a-fA-F-]{36}, so 36 dashes pass and
        # one read-only GET is sent; the id echo check then returns None.
        transport = Recorder({"id": "other"})
        self.assertIsNone(PaperClient(self.cfg, transport=transport).activity_order_identity("-" * 36))
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(transport.calls[0][0], "GET")


class EquityGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = armed_config(self.tmp.name)
        self.venue = FakeVenue(self.cfg)
        self.client = self.venue.client
        self.journal = Journal(self.cfg.db_path)
        self.risk = RiskConfig(**self.cfg.risk_overrides)

    def test_buy_authority_refuses_outside_the_stock_session_cutoff(self):
        self.client._require_equity_buy_authority(self.journal)  # 9:35 ET: allowed
        self.venue.now = datetime(2026, 10, 16, 19, 55, tzinfo=timezone.utc)  # 3:55 PM ET
        with self.assertRaisesRegex(PaperDisabled, "outside the stock session cutoff"):
            self.client._require_equity_buy_authority(self.journal)
        self.venue.now = datetime(2026, 10, 17, 14, 0, tzinfo=timezone.utc)  # Saturday
        with self.assertRaisesRegex(PaperDisabled, "outside the stock session cutoff"):
            self.client._require_equity_buy_authority(self.journal)

    def test_buy_budget_requires_a_valid_protective_stop(self):
        for stop in (None, "abc", "NaN", "0", "-1", "10", "10.50"):
            with self.subTest(stop=stop), self.assertRaisesRegex(PaperDisabled, "valid protective stop"):
                self.client._require_equity_buy_budget(Decimal(1), Decimal("10"), stop, self.risk, day_trade=False)
        self.client._require_equity_buy_budget(Decimal(1), Decimal("10"), "9.90", self.risk, day_trade=False)
        self.client._require_equity_buy_budget(Decimal(1), Decimal("10"), "9.90", self.risk, day_trade=True)

    def slot(self, orders=(), positions=()):
        with patch.object(self.client, "open_orders", return_value=list(orders) if orders is not None else None), \
                patch.object(self.client, "positions", return_value=list(positions)):
            return self.client._require_empty_equity_slot(self.journal)

    def test_slot_skips_journaled_sells_and_acknowledged_buys(self):
        self.journal.append("paper-test", "paper_order_requested",
                            {"client_order_id": "mlab_sell", "intent": {"symbol": "DEMO-A", "side": "sell"}},
                            key="paper-request:mlab_sell")
        self.journal.append("paper-test", "paper_order_requested",
                            {"client_order_id": "mlab_buy", "intent": {"symbol": "DEMO-A", "side": "buy"}},
                            key="paper-request:mlab_buy")
        self.journal.append("paper-test", "paper_order_acknowledged", {"client_order_id": "mlab_buy"},
                            key="ack:mlab_buy")
        with patch.object(self.client, "order_by_client_id", side_effect=AssertionError("looked up")):
            self.assertIsNone(self.slot())

    def test_slot_refuses_unreadable_journaled_buys(self):
        for payload in ({"client_order_id": "mlab_x", "intent": {"symbol": "DEMO-A"}},
                        {"intent": {"symbol": "DEMO-A", "side": "buy"}},
                        {"client_order_id": "mlab_y"}):
            with self.subTest(payload=payload):
                tmp = tempfile.TemporaryDirectory()
                self.addCleanup(tmp.cleanup)
                journal = Journal(tmp.name + "/j.sqlite3")
                journal.append("day-trade-test", "day_trade_order_requested", payload,
                               key="paper-request:" + str(payload.get("client_order_id", "none")))
                with self.assertRaisesRegex(PaperDisabled, "exposure could not be verified"):
                    self.client._require_empty_equity_slot(journal)

    def test_slot_refuses_unreadable_broker_rows(self):
        cases = [
            dict(orders=None),
            dict(orders=["row"]),
            dict(orders=[{"side": "buy"}]),
            dict(orders=[{"symbol": "", "side": "buy"}]),
            dict(orders=[{"symbol": "DEMO-A", "side": "short"}]),
            dict(orders=[{"symbol": "DEMO-A"}]),
            dict(positions=[{"symbol": "DEMO-A"}]),
            dict(positions=[{"symbol": "DEMO-A", "qty": "abc"}]),
            dict(positions=[{"symbol": "DEMO-A", "qty": "Infinity"}]),
            dict(positions=[{"symbol": 5, "qty": "1"}]),
        ]
        for case in cases:
            with self.subTest(case=case):
                with self.assertRaisesRegex(PaperDisabled, "exposure could not be verified"):
                    self.slot(**case)

    def test_slot_ignores_working_sells_and_flat_positions(self):
        self.assertIsNone(self.slot(orders=[{"symbol": "DEMO-A", "side": "sell"}],
                                    positions=[{"symbol": "DEMO-A", "qty": "0"}, {"symbol": "DEMO-B", "qty": "0.000"}]))
        with self.assertRaisesRegex(PaperDisabled, "already occupied"):
            self.slot(positions=[{"symbol": "DEMO-A", "qty": "-1"}])
        self.assertEqual(mutations(self.venue.calls), [])

    def test_day_trade_scope_guards_before_any_order(self):
        cfg = replace(self.cfg, day_trade_profile=DAY_TRADE_PROFILE)
        self.client.config = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
        scope = DayTradeScope(DAY_TRADE_PROFILE, "fixture-scope", frozenset(cfg.watchlist))
        intent, quote = approved(FakeVenue(self.cfg))
        day_intent = dict(intent, symbol="FAKE", profile=scope.profile, config_id=scope.config_id,
                          risk_config_id=RiskConfig(**cfg.risk_overrides).config_id)
        submit = lambda i, q: self.client.submit(i, self.journal, "paper-test", quote=q,
                                                 guard=lambda: True, scope=scope)
        with self.assertRaisesRegex(PaperDisabled, "Unapproved intention environment or profile"):
            submit(dict(day_intent, profile="other"), dict(quote, symbol="FAKE"))
        with self.assertRaisesRegex(PaperDisabled, "Day-trade profile or configuration changed"):
            submit(dict(day_intent, config_id="changed"), dict(quote, symbol="FAKE"))
        # Approved large-cap profile on the intent, but not the session's profile.
        large_cap = dict(day_intent, profile=intent["profile"])
        if large_cap["profile"] != scope.profile:
            with self.assertRaisesRegex(PaperDisabled, "Day-trade profile or configuration changed"):
                submit(large_cap, dict(quote, symbol="FAKE"))
        other_profile = replace(self.client.config, day_trade_profile="")
        with patch.object(self.client, "config", other_profile), patch.object(
                Config, "paper_blockers", return_value=[]):
            with self.assertRaisesRegex(PaperDisabled, "Day-trade profile or configuration changed"):
                submit(day_intent, dict(quote, symbol="FAKE"))
        # The day-trade session never takes a large-cap watchlist symbol or crypto.
        for symbol in ("DEMO-A", "BTC/USD"):
            with self.subTest(symbol=symbol), self.assertRaises((PaperDisabled, ValueError)) as caught:
                submit(dict(day_intent, symbol=symbol), dict(quote, symbol=symbol))
            if symbol == "DEMO-A":
                self.assertIn("another paper session", str(caught.exception))
        self.assertEqual(mutations(self.venue.calls), [])
        self.assertFalse(self.journal.events(event_type="day_trade_order_requested"))


class ReplaceEdgeTests(unittest.TestCase):
    """Replace a journaled paper SELL (no entry slot) on the fake venue."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = armed_config(self.tmp.name)
        self.venue = FakeVenue(self.cfg)
        self.client = self.venue.client
        self.journal = Journal(self.cfg.db_path)
        intent, quote = approved(self.venue)
        self.order = self.client.submit(dict(intent, side="sell", setup_id="protective"), self.journal,
                                        "paper-test", quote=quote, guard=lambda: None)
        self.patch_error = None
        original = self.venue.request

        def transport(method, url, headers, payload):
            if method == "PATCH":
                self.venue.calls.append({"method": method, "url": url, "payload": payload})
                if self.patch_error:
                    raise self.patch_error
                order = self.venue.orders[self.order["client_order_id"]]
                order.update(payload)
                return dict(order)
            return original(method, url, headers, payload)
        self.client._transport = transport
        self.before = len(mutations(self.venue.calls))

    def patches(self):
        return [c for c in self.venue.calls if c["method"] == "PATCH"]

    def replace(self, order=None, **kw):
        kw.setdefault("limit_price", "9.80")
        return self.client.replace(order or self.order, self.journal, "paper-test", **kw)

    def test_blockers_guard_and_identity_refusals_send_nothing(self):
        with patch.object(Config, "paper_blockers", return_value=["kill_switch_engaged"]):
            with self.assertRaisesRegex(PaperDisabled, "Paper execution is blocked: kill_switch_engaged"):
                self.replace()
        with self.assertRaisesRegex(PaperDisabled, "Replacement service is stopping"):
            self.replace(guard=lambda: False)
        with self.assertRaisesRegex(PaperDisabled, "Replacement service is stopping"):
            self.replace(guard=lambda: None)  # must be exactly True
        for order in ({"id": "x", "client_order_id": "other_1"}, {"id": "bad id!", "client_order_id": "mlab_1"}):
            with self.subTest(order=order), self.assertRaisesRegex(PaperDisabled, "Only this worker's known"):
                self.replace(order)
        with self.assertRaisesRegex(PaperDisabled, "absent from the durable request journal"):
            self.replace({"id": "fake-9", "client_order_id": "mlab_unknown"})
        with self.assertRaisesRegex(BrokerError, "could not be reconciled before replacement"):
            self.replace(dict(self.order, id="fake-99"))
        self.assertEqual(self.patches(), [])

    def test_change_validation(self):
        for qty in ("0", "-1", "1.5", "NaN"):
            with self.subTest(qty=qty), self.assertRaisesRegex(ValueError, "positive whole-share"):
                self.replace(qty=qty, limit_price=None)
        for price in ("0", "-1", "Infinity"):
            with self.subTest(price=price), self.assertRaisesRegex(ValueError, "positive and finite"):
                self.replace(limit_price=price)
        for price in ("9.815", "0.12345"):
            with self.subTest(price=price), self.assertRaisesRegex(ValueError, "tick precision"):
                self.replace(limit_price=price)
        with self.assertRaisesRegex(ValueError, "needs a new quantity or limit price"):
            self.replace(limit_price=None)
        self.assertEqual(self.patches(), [])

    def test_terminal_order_is_resolved_without_patch(self):
        stored = self.venue.orders[self.order["client_order_id"]]
        stored.update(status="filled", filled_qty=stored["qty"], filled_avg_price="9.81")
        result = self.replace()
        self.assertEqual(result["status"], "filled")
        event = self.journal.event_by_key("replace-resolved:paper-test:%s:filled" % self.order["id"])
        self.assertEqual(event["payload"]["fill"], {"filled_qty": stored["qty"], "filled_avg_price": "9.81"})
        self.assertEqual(self.patches(), [])

    def test_invalid_side_is_refused(self):
        self.venue.orders[self.order["client_order_id"]]["side"] = "short"
        with self.assertRaisesRegex(PaperDisabled, "Invalid equity order side"):
            self.replace()
        self.assertEqual(self.patches(), [])

    def test_three_attempt_limit(self):
        for attempt in (1, 2, 3):
            self.replace(limit_price="9.%02d" % (80 - attempt))
        self.assertEqual(len(self.patches()), 3)
        with self.assertRaisesRegex(BrokerError, "Replacement retry limit reached"):
            self.replace(limit_price="9.70")
        self.assertEqual(len(self.patches()), 3)

    def test_gate_change_after_durable_attempt_records_not_sent(self):
        answers = iter([True, True, False])
        with self.assertRaisesRegex(PaperDisabled, "Replacement service is stopping"):
            self.replace(guard=lambda: next(answers))
        oid = self.order["id"]
        self.assertTrue(self.journal.event_by_key("replace-request:%s:1" % oid))
        not_sent = self.journal.event_by_key("replace-not-sent:%s:1" % oid)
        self.assertEqual(not_sent["payload"]["reason"], "execution_gate_changed")
        self.assertEqual(self.patches(), [])

    def test_patch_failure_is_recorded_unconfirmed_and_reraised(self):
        self.patch_error = BrokerError("Alpaca HTTP 503", 503)
        with self.assertRaises(BrokerError) as caught:
            self.replace()
        self.assertEqual(caught.exception.status, 503)
        event = self.journal.event_by_key("replace-unconfirmed:%s:1" % self.order["id"])
        self.assertEqual(event["payload"]["http_status"], 503)
        self.assertEqual(event["payload"]["fill"], {"filled_qty": None, "filled_avg_price": None})
        self.assertEqual(len(self.patches()), 1)
        self.assertTrue(self.patches()[0]["url"].startswith("https://paper-api.alpaca.markets/v2/orders/"))

    def test_acknowledged_replace_keeps_missing_fill_unknown(self):
        result = self.replace(qty=self.order["qty"])
        self.assertEqual(result["limit_price"], "9.80")
        event = self.journal.event_by_key("replace-ack:%s:1" % self.order["id"])
        self.assertEqual(event["payload"]["fill"], {"filled_qty": "0", "filled_avg_price": None})
        self.assertEqual(self.patches()[0]["payload"],
                         {"qty": self.order["qty"], "limit_price": "9.80", "time_in_force": "day"})


if __name__ == "__main__":
    unittest.main()
