"""Offline coverage for momentum/oanda.py (OANDA v20 PRACTICE adapter).

No network, no real keys, no orders: every REST/stream call goes to an
injected fake transport or a fake opener assigned to ``client._opener``.
The fake token/account are the same placeholders used by the existing
OANDA practice tests.
"""
from datetime import datetime, timezone
from decimal import Decimal
from io import BytesIO
import re
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from momentum import oanda
from momentum.config import Config
from momentum.forex_risk import ForexRiskConfig
from momentum.oanda import (
    MAX_RESPONSE_BYTES, OandaHostError, OandaPracticeClient, OandaPracticeDisabled,
    OandaPracticeError, OandaPracticeStreamClient, PRACTICE_REST_ORIGIN,
    PRACTICE_STREAM_ORIGIN, assert_practice_url, instrument_code,
    parse_forex_watchlist, redact_secret, validate_account_id, validate_token,
)
from momentum.paper_risk import FOREX_PRACTICE_FEED, RiskLimits
from test_forex_leverage_execution import (
    ACCOUNT, TOKEN, armed_practice_config, base_fx_state, base_paper_state,
)

NOW = datetime(2026, 11, 24, 18, 0, 0, tzinfo=timezone.utc)
ACCOUNT_PATH = f"/v3/accounts/{ACCOUNT}"


def observe_config(**changes):
    values = dict(mode="paper", oanda_practice_api_token=TOKEN,
                  oanda_practice_account_id=ACCOUNT)
    values.update(changes)
    return SimpleNamespace(**values)


class FakeResponse:
    def __init__(self, raw):
        self._raw = raw
        self.read_sizes = []

    def read(self, size=-1):
        self.read_sizes.append(size)
        return self._raw if size < 0 else self._raw[:size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    """Stands in for the no-redirect opener; records requests, never connects."""

    def __init__(self, raw=b"", error=None):
        self.raw = raw
        self.error = error
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append((request, timeout))
        if self.error is not None:
            raise self.error
        return FakeResponse(self.raw)


def http_error(code):
    return HTTPError(PRACTICE_REST_ORIGIN + ACCOUNT_PATH, code, "err", {}, BytesIO(b"secret body " + TOKEN.encode()))


class HelperValidationTests(unittest.TestCase):
    def test_no_redirect_handler_refuses_with_status(self):
        with self.assertRaises(OandaPracticeError) as ctx:
            oanda._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://api-fxtrade.oanda.com/")
        self.assertEqual(ctx.exception.status, 302)
        self.assertIn("redirects are not allowed", str(ctx.exception))

    def test_error_defaults_and_redaction(self):
        self.assertEqual(str(OandaPracticeError()), "oanda_practice_unavailable")
        self.assertIsNone(OandaPracticeError().status)
        self.assertEqual(str(OandaHostError()), "non_practice_host_refused")
        self.assertEqual(redact_secret(""), "")
        self.assertEqual(redact_secret(None), "")
        self.assertEqual(redact_secret(TOKEN), "***")

    def test_account_id_validation(self):
        self.assertEqual(validate_account_id(ACCOUNT), ACCOUNT)
        for bad in (None, 123, "", "abc", "-leading-dash", "has space 1", "a" * 81, "001/../x"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_account_id(bad)

    def test_account_id_traversal_check_is_defense_in_depth(self):
        # ACCOUNT_ID only allows [A-Za-z0-9-], so the "..", "/" and "\\" check is
        # unreachable today; it still refuses if the regex is ever loosened.
        with mock.patch.object(oanda, "ACCOUNT_ID", re.compile(r"^.{5,80}$")):
            for bad in ("001..002", "001/002", "001\\002"):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    validate_account_id(bad)

    def test_token_validation(self):
        self.assertEqual(validate_token(TOKEN), TOKEN)
        for bad in (None, 42, "short", "has a space in it", "x" * 513, "tab\tinside_token"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                validate_token(bad)

    def test_instrument_code_normalizes_and_refuses(self):
        self.assertEqual(instrument_code(" eur/usd "), "EUR_USD")
        self.assertEqual(oanda.display_pair("gbp_usd"), "GBP/USD")
        for bad in (None, 5, "EURUSD", "EUR-USD", "EU/USD", "BTC/USDT"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                instrument_code(bad)

    def test_watchlist_skips_blank_items_and_bounds(self):
        self.assertEqual(parse_forex_watchlist(None), ())
        self.assertEqual(parse_forex_watchlist("  "), ())
        self.assertEqual(parse_forex_watchlist("EUR_USD, ,gbp/usd,"), ("EUR/USD", "GBP/USD"))
        with self.assertRaises(ValueError):
            parse_forex_watchlist(",,")  # only blanks -> zero pairs
        with self.assertRaises(ValueError):
            parse_forex_watchlist("EUR/USD,EUR_USD")  # duplicate after normalization
        with self.assertRaises(ValueError):
            parse_forex_watchlist("EUR/USD,USD/MXN")  # not on the allowlist

    def test_host_and_environment_overrides(self):
        oanda.refuse_host_overrides(None)
        oanda.refuse_host_overrides({"OANDA_API_URL": "", "OANDA_ENVIRONMENT": " Practice "})
        with self.assertRaises(ValueError):
            oanda.refuse_host_overrides({"OANDA_STREAM_HOST": "stream-fxtrade.oanda.com"})
        with self.assertRaises(ValueError):
            oanda.refuse_host_overrides({"OANDA_ENV": "live"})

    def test_public_prefixed_secrets_refused(self):
        oanda.refuse_public_oanda_secrets(None)
        oanda.refuse_public_oanda_secrets({1: "x", "VITE_OANDA_API_TOKEN": "", "OANDA_API_TOKEN": "x",
                                           "VITE_SUPABASE_URL": "x"})
        for key in ("VITE_OANDA_PRACTICE_API_TOKEN", "next_public_oanda_account_id",
                    "PUBLIC_OANDA_TOKEN_V2"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                oanda.refuse_public_oanda_secrets({key: "value"})


class PracticeUrlTests(unittest.TestCase):
    REST = PRACTICE_REST_ORIGIN + ACCOUNT_PATH
    STREAM = PRACTICE_STREAM_ORIGIN + ACCOUNT_PATH + "/pricing/stream"

    def test_accepts_exact_practice_urls(self):
        self.assertEqual(assert_practice_url(self.REST).path, ACCOUNT_PATH)
        self.assertEqual(assert_practice_url(self.STREAM, role="stream").netloc,
                         "stream-fxpractice.oanda.com")

    def test_refuses_bad_role_type_length_and_characters(self):
        for url, role in ((self.REST, "admin"), (None, "rest"), ("", "rest"),
                          (self.REST + "/" + "a" * 2048, "rest"),
                          (self.REST + "\\x", "rest"), (self.REST + " x", "rest")):
            with self.subTest(url=str(url)[:60], role=role), self.assertRaises(OandaHostError):
                assert_practice_url(url, role=role)

    def test_refuses_scheme_fragment_params_host_and_path_tricks(self):
        bad = (
            "http://api-fxpractice.oanda.com" + ACCOUNT_PATH,
            self.REST + "#frag",
            self.REST + ";p=1",
            "https://api-fxpractice.oanda.com.:443" + ACCOUNT_PATH,
            "https://user@api-fxpractice.oanda.com" + ACCOUNT_PATH,
            "https://api-fxtrade.oanda.com" + ACCOUNT_PATH,
            "https://api-fxpractice.oanda.com/v2/accounts",
            "https://api-fxpractice.oanda.com/v3/../v3/accounts",
            "https://api-fxpractice.oanda.com/v3//accounts",
            PRACTICE_REST_ORIGIN + ACCOUNT_PATH + "/pricing/stream",  # rest role on a stream path
        )
        for url in bad:
            with self.subTest(url=url), self.assertRaises(OandaHostError):
                assert_practice_url(url)
        with self.assertRaises(OandaHostError):
            assert_practice_url(PRACTICE_STREAM_ORIGIN + ACCOUNT_PATH + "/pricing", role="stream")

    def test_hostname_port_and_userinfo_checks_are_defense_in_depth(self):
        # netloc must equal the allowed host exactly, so hostname/port/userinfo
        # can only differ if urlsplit misparses. Simulate that to pin the checks.
        good = oanda.urlsplit(self.REST)

        class Parts:
            scheme, fragment, path, netloc = good.scheme, "", good.path, good.netloc
            hostname, port, username, password = good.hostname, None, None, None

        for attr, value in (("hostname", "api-fxtrade.oanda.com"), ("port", 8443),
                            ("username", "u"), ("password", "p")):
            parts = Parts()
            setattr(parts, attr, value)
            with self.subTest(attr=attr), mock.patch.object(oanda, "urlsplit", return_value=parts), \
                    self.assertRaises(OandaHostError):
                assert_practice_url(self.REST)

    def test_json_helpers(self):
        self.assertEqual(oanda._unique_json([("a", 1), ("b", 2)]), {"a": 1, "b": 2})
        with self.assertRaises(ValueError):
            oanda._unique_json([("a", 1), ("a", 2)])
        with self.assertRaises(ValueError):
            oanda._reject_constant("NaN")


class RestHttpTests(unittest.TestCase):
    def client(self, raw=b"", error=None):
        client = OandaPracticeClient(observe_config())
        opener = FakeOpener(raw, error)
        client._opener = opener
        return client, opener

    def test_default_transport_is_http_and_str_is_redacted(self):
        client, _ = self.client()
        self.assertEqual(client._transport, client._http)
        self.assertNotIn(TOKEN, str(client))
        self.assertIn("token='***'", str(client))
        empty = OandaPracticeClient(SimpleNamespace(mode="paper"))
        self.assertIn("account_configured=False", repr(empty))
        self.assertIn("token=''", repr(empty))
        self.assertIsInstance(empty.clock(), datetime)

    def test_get_parses_decimal_json_through_fake_opener(self):
        client, opener = self.client(b'{"account": {"balance": 100.25, "id": "x"}}')
        data = client.account()
        self.assertEqual(data["account"]["balance"], Decimal("100.25"))
        request, timeout = opener.requests[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(request.full_url, PRACTICE_REST_ORIGIN + ACCOUNT_PATH)
        self.assertIsNone(request.data)
        self.assertEqual(timeout, 12)
        self.assertEqual(request.get_header("Authorization"), "Bearer " + TOKEN)

    def test_post_encodes_json_body(self):
        client, opener = self.client(b'{"ok": true}')
        url = PRACTICE_REST_ORIGIN + ACCOUNT_PATH + "/orders"
        self.assertEqual(client._http("POST", url, {"Content-Type": "application/json"}, {"order": {"units": "1"}}),
                         {"ok": True})
        request, _ = opener.requests[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b'{"order": {"units": "1"}}')

    def test_empty_body_returns_none(self):
        client, _ = self.client(b"")
        self.assertIsNone(client.summary())

    def test_refuses_non_practice_host_before_opening(self):
        client, opener = self.client(b"{}")
        with self.assertRaises(OandaHostError):
            client._http("GET", "https://api-fxtrade.oanda.com" + ACCOUNT_PATH, {}, None)
        self.assertEqual(opener.requests, [])

    def test_payload_limit_and_invalid_json_shapes(self):
        cases = (
            (b"x" * (MAX_RESPONSE_BYTES + 1), "exceeded the payload limit"),
            (b"[1, 2]", "invalid JSON"),
            (b'{"a": 1, "a": 2}', "invalid JSON"),
            (b'{"a": NaN}', "invalid JSON"),
            (b"not json", "invalid JSON"),
            (b"\xff\xfe\x00", "invalid JSON"),
        )
        for raw, message in cases:
            client, _ = self.client(raw)
            with self.subTest(raw=raw[:20]), self.assertRaises(OandaPracticeError) as ctx:
                client.account()
            self.assertIn(message, str(ctx.exception))

    def test_reads_at_most_limit_plus_one(self):
        client, _ = self.client(b"{}")
        response = FakeResponse(b"{}")
        client._opener = SimpleNamespace(open=lambda request, timeout=None: response)
        client.account()
        self.assertEqual(response.read_sizes, [MAX_RESPONSE_BYTES + 1])

    def test_transport_errors_are_wrapped_without_secrets(self):
        cases = (
            (http_error(401), "OANDA practice HTTP 401", 401),
            (URLError("dns down " + TOKEN), "connection failed or timed out", None),
            (TimeoutError("slow"), "connection failed or timed out", None),
            (ConnectionResetError("reset"), "connection failed or timed out", None),
            (OandaPracticeError("HTTP redirects are not allowed for credential-bearing requests", 301),
             "redirects are not allowed", 301),
        )
        for error, message, status in cases:
            client, _ = self.client(error=error)
            with self.subTest(error=type(error).__name__), self.assertRaises(OandaPracticeError) as ctx:
                client.account()
            self.assertIn(message, str(ctx.exception))
            self.assertEqual(ctx.exception.status, status)
            self.assertNotIn(TOKEN, str(ctx.exception))


class RequestGateTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def transport(method, url, headers, payload):
            self.calls.append((method, url, headers, payload))
            return {"ok": True}

        self.transport = transport
        self.client = OandaPracticeClient(observe_config(), transport=transport, clock=lambda: NOW)

    def last(self):
        method, url, _, payload = self.calls[-1]
        parts = urlsplit(url)
        return method, parts.path, parse_qs(parts.query), payload

    def test_observe_requires_paper_mode_and_credentials(self):
        for cfg in (observe_config(mode="demo"), observe_config(oanda_practice_api_token=""),
                    observe_config(oanda_practice_account_id=None)):
            client = OandaPracticeClient(cfg, transport=self.transport)
            with self.subTest(cfg=vars(cfg).get("mode")), self.assertRaises(OandaPracticeDisabled):
                client.account()
        self.assertEqual(self.calls, [])

    def test_every_read_endpoint_hits_its_fixed_path(self):
        self.client.account()
        self.assertEqual(self.last()[:2], ("GET", ACCOUNT_PATH))
        self.client.summary()
        self.assertEqual(self.last()[1], ACCOUNT_PATH + "/summary")
        self.client.instruments()
        self.assertEqual(self.last()[1:3], (ACCOUNT_PATH + "/instruments", {}))
        self.client.instruments(("EUR/USD", "usd_jpy"))
        self.assertEqual(self.last()[2], {"instruments": ["EUR_USD,USD_JPY"]})
        self.client.latest_prices(("GBP/USD",))
        self.assertEqual(self.last()[2], {"instruments": ["GBP_USD"], "includeHomeConversions": ["false"]})
        self.client.positions()
        self.assertEqual(self.last()[1], ACCOUNT_PATH + "/positions")
        self.client.open_positions()
        self.assertEqual(self.last()[1], ACCOUNT_PATH + "/openPositions")
        self.client.open_trades()
        self.assertEqual(self.last()[1], ACCOUNT_PATH + "/openTrades")
        self.client.trades(state="CLOSED", count=5)
        self.assertEqual(self.last()[1:3], (ACCOUNT_PATH + "/trades", {"state": ["CLOSED"], "count": ["5"]}))
        self.client.pending_orders()
        self.assertEqual(self.last()[1], ACCOUNT_PATH + "/pendingOrders")
        self.assertTrue(all(c[0] == "GET" and c[3] is None for c in self.calls))
        self.assertEqual(len(self.calls), 10)

    def test_candles_path_params_and_validation(self):
        self.client.candles("eur/usd", granularity="M5", count=3)
        self.assertEqual(self.last()[1:3], ("/v3/instruments/EUR_USD/candles",
                                            {"price": ["MBA"], "granularity": ["M5"], "count": ["3"]}))
        self.client.candles("USD_JPY", granularity="W", count=500)
        for kwargs in ({"granularity": "X1"}, {"granularity": 5}, {"granularity": "M1000"},
                       {"count": 0}, {"count": 501}, {"count": True}, {"count": "10"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.client.candles("EUR/USD", **kwargs)
        self.assertEqual(len(self.calls), 2)

    def test_trades_filter_validation(self):
        for kwargs in ({"state": "PENDING"}, {"count": 0}, {"count": 501}, {"count": False}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.client.trades(**kwargs)
        self.assertEqual(self.calls, [])

    def test_account_scoped_candles_path_is_allowed(self):
        self.client._request("GET", ACCOUNT_PATH + "/instruments/EUR_USD/candles")
        self.assertEqual(self.last()[1], ACCOUNT_PATH + "/instruments/EUR_USD/candles")

    def test_request_refuses_bad_method_body_path_and_query(self):
        with self.assertRaises(OandaPracticeError):
            self.client._request("HEAD", ACCOUNT_PATH)
        with self.assertRaises(OandaPracticeError):
            self.client._request("GET", ACCOUNT_PATH, payload={"x": 1})
        with self.assertRaises(OandaPracticeError):
            self.client._request("GET", ACCOUNT_PATH, params=[("a", "b")])
        for path in (None, "/v2/accounts", ACCOUNT_PATH + "?x=1", ACCOUNT_PATH + "#f",
                     "/v3/https://evil", "/v3/accounts/../x", "/v3/accounts/OTHER-ACCOUNT",
                     "/v3/instruments/EURUSD/candles", ACCOUNT_PATH + "/orders/1/cancel"):
            with self.subTest(path=path), self.assertRaises(OandaPracticeError):
                self.client._request("GET", path)
        self.assertEqual(self.calls, [])

    def test_mutating_methods_hit_execution_gate_before_method_check(self):
        for method in ("PATCH", "DELETE", "POST", "PUT"):
            with self.subTest(method=method), self.assertRaises(OandaPracticeDisabled):
                self.client._request(method, ACCOUNT_PATH + "/orders")
        self.assertEqual(self.calls, [])


class ExecutionGateTests(unittest.TestCase):
    def test_execution_ready_order_of_refusals(self):
        armed = dict(oanda_environment="practice", oanda_practice_orders_enabled=True,
                     paper_enabled=True, paper_blockers=lambda: [])
        cases = (
            (dict(armed, oanda_environment="fxtrade"), "OANDA_ENVIRONMENT"),
            (dict(armed, oanda_practice_orders_enabled="true"), "OANDA_PRACTICE_ORDERS_ENABLED"),
            (dict(armed, paper_enabled=False), "PAPER_TRADING_ENABLED"),
            (dict(armed, paper_blockers=lambda: ["kill_switch"]), "paper lock: kill_switch"),
            ({k: v for k, v in armed.items() if k != "paper_blockers"}, "paper_lock_unavailable"),
        )
        for changes, message in cases:
            client = OandaPracticeClient(observe_config(**changes), transport=lambda *a: self.fail("transport"))
            with self.subTest(message=message), self.assertRaises(OandaPracticeDisabled) as ctx:
                client.cancel_order("123")
            self.assertIn(message, str(ctx.exception))
        ok = OandaPracticeClient(observe_config(**armed), transport=lambda *a: {"ok": 1})
        ok._execution_ready()


class SubmitOrderTests(unittest.TestCase):
    BASE = {"instrument": "EUR_USD", "units": "20", "price": "1.0833",
            "stop_loss_price": "1.0780", "client_order_id": "fx-cov-1"}

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cfg = armed_practice_config(self._tmp.name)
        self.calls = []

        def transport(method, url, headers, payload):
            self.calls.append((method, url, payload))
            return {"orderCreateTransaction": {"id": "1"}}

        self.client = OandaPracticeClient(self.cfg, transport=transport, clock=lambda: NOW)

    def submit(self, client=None, **changes):
        intent = dict(self.BASE)
        intent.update(changes)
        intent = {k: v for k, v in intent.items() if v is not ...}
        kwargs = {"risk_state": base_paper_state(), "forex_state": base_fx_state()}
        return (client or self.client).submit_order(intent, **kwargs)

    def order(self):
        method, url, payload = self.calls[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(urlsplit(url).path, ACCOUNT_PATH + "/orders")
        return payload["order"]

    def assertRejected(self, message, **changes):
        before = len(self.calls)
        with self.assertRaises(OandaPracticeError) as ctx:
            self.submit(**changes)
        self.assertIn(message, str(ctx.exception))
        self.assertEqual(len(self.calls), before, "rejected intent must not reach transport")

    def test_default_limit_order_shape(self):
        self.submit()
        self.assertEqual(self.order(), {
            "instrument": "EUR_USD", "units": "20", "type": "LIMIT", "timeInForce": "GTC",
            "positionFill": "DEFAULT", "stopLossOnFill": {"price": "1.0780", "timeInForce": "GTC"},
            "clientExtensions": {"id": "fx-cov-1"}, "price": "1.0833",
        })

    def test_alternate_field_names(self):
        self.submit(instrument=..., units=..., stop_loss_price=..., client_order_id=...,
                    symbol="eur/usd", quantity="-20", price="1.0833",
                    stopLossOnFill={"price": "1.0890"}, clientExtensions={"id": "fx-alt"},
                    type="market_if_touched", timeInForce="gfd",
                    takeProfitOnFill={"price": "1.0700"})
        order = self.order()
        self.assertEqual(order["units"], "-20")
        self.assertEqual(order["type"], "MARKET_IF_TOUCHED")
        self.assertEqual(order["timeInForce"], "GFD")
        self.assertEqual(order["stopLossOnFill"]["price"], "1.0890")
        self.assertEqual(order["clientExtensions"], {"id": "fx-alt"})
        self.assertEqual(order["takeProfitOnFill"], {"price": "1.0700", "timeInForce": "GTC"})

    def test_intent_shape_size_and_price_refusals(self):
        with self.assertRaises(OandaPracticeError):
            self.client.submit_order(["not", "a", "dict"], risk_state=base_paper_state(),
                                     forex_state=base_fx_state())
        with self.assertRaises(ValueError):
            self.submit(instrument="EURUSD")
        for changes in ({"units": "abc"}, {"price": "x"}, {"units": "0"}, {"units": "NaN"},
                        {"price": "0"}, {"price": "-1"}, {"price": "Infinity"}, {"price": ...}):
            with self.subTest(changes=changes):
                self.assertRejected("Invalid practice order size or price", **changes)

    def test_stop_loss_refusals(self):
        self.assertRejected("stop_loss_required", stop_loss_price=...)
        self.assertRejected("stop_loss_required", stop_loss_price=" ")
        self.assertRejected("stop_loss_required", stop_loss_price=..., stopLossOnFill={"price": ""})
        self.assertRejected("invalid_stop_loss", stop_loss_price="abc")
        self.assertRejected("invalid_stop_loss", stop_loss_price="0")
        self.assertRejected("invalid_stop_loss", stop_loss_price="sNaN")

    def test_client_id_and_type_refusals(self):
        self.assertRejected("bounded client order id", client_order_id=...)
        self.assertRejected("bounded client order id", client_order_id="has space")
        self.assertRejected("bounded client order id", client_order_id=..., clientExtensions="fx-1")
        self.assertRejected("bounded client order id", client_order_id="x" * 65)
        self.assertRejected("Unsupported OANDA practice order type", type="STOP")

    def test_state_and_feed_requirements(self):
        with self.assertRaises(OandaPracticeError) as ctx:
            self.client.submit_order(dict(self.BASE), risk_state={}, forex_state=base_fx_state())
        self.assertIn("RiskState is required", str(ctx.exception))
        with self.assertRaises(OandaPracticeError) as ctx:
            self.client.submit_order(dict(self.BASE), risk_state=base_paper_state(), forex_state={})
        self.assertIn("ForexRiskState is required", str(ctx.exception))
        with self.assertRaises(OandaPracticeError):
            self.client.submit_order(dict(self.BASE), risk_state=base_paper_state(),
                                     forex_state=base_fx_state(), limits=SimpleNamespace(feed=None))
        self.client.submit_order(dict(self.BASE), risk_state=base_paper_state(), forex_state=base_fx_state(),
                                 limits=RiskLimits(feed=FOREX_PRACTICE_FEED),
                                 forex_config=ForexRiskConfig())
        self.assertEqual(len(self.calls), 1)

    def test_conversion_rates_decimal_passthrough_and_invalid(self):
        self.submit(instrument="EUR_GBP", price="0.85", stop_loss_price="0.84",
                    base_to_usd_rate=Decimal("1.08"), quote_to_usd_rate="",
                    pair_margin_rate=None, client_order_id="fx-cross")
        self.assertEqual(self.order()["instrument"], "EUR_GBP")
        self.assertRejected("Invalid forex conversion or margin rate", base_to_usd_rate="abc")
        self.assertRejected("Invalid forex conversion or margin rate", pair_margin_rate=object())

    def test_leverage_and_paper_risk_rejections(self):
        self.assertRejected("forex_leverage_rejected:cross_pair_usd_rate_missing",
                            instrument="EUR_GBP", price="0.85", stop_loss_price="0.84")
        with self.assertRaises(OandaPracticeError) as ctx:
            self.client.submit_order(dict(self.BASE), risk_state=base_paper_state(kill_switch=True),
                                     forex_state=base_fx_state())
        self.assertTrue(str(ctx.exception).startswith("paper_risk_rejected:"))
        self.assertEqual(self.calls, [])

    def test_time_in_force_rules(self):
        self.assertRejected("MARKET practice orders require FOK or IOC", type="MARKET", time_in_force="GTC")
        self.assertRejected("Unsupported timeInForce", time_in_force="DAY")
        self.submit(type="market")
        order = self.order()
        self.assertEqual(order["timeInForce"], "FOK")
        self.assertNotIn("price", order)
        self.assertNotIn("priceBound", order)
        self.submit(type="MARKET", time_in_force="ioc", client_order_id="fx-ioc")
        self.assertEqual(self.order()["timeInForce"], "IOC")

    def test_market_price_bound(self):
        self.submit(type="MARKET", price_bound="1.0840")
        self.assertEqual(self.order()["priceBound"], "1.0840")
        self.submit(type="MARKET", priceBound="1.0820", units="-20", stop_loss_price="1.0890",
                    client_order_id="fx-sell")
        self.assertEqual(self.order()["priceBound"], "1.0820")
        self.submit(type="MARKET", price_bound=" ", client_order_id="fx-blank")
        self.assertNotIn("priceBound", self.order())
        for changes, message in (
            ({"price_bound": "abc"}, "Invalid priceBound"),
            ({"price_bound": "0"}, "Invalid priceBound"),
            ({"price_bound": "Infinity"}, "Invalid priceBound"),
            ({"price_bound": "1.0800"}, "Buy priceBound cannot be below"),
            ({"price_bound": "1.0900", "units": "-20", "stop_loss_price": "1.0890"},
             "Sell priceBound cannot be above"),
        ):
            with self.subTest(changes=changes):
                self.assertRejected(message, type="MARKET", **changes)

    def test_take_profit(self):
        self.submit(take_profit_price="1.0900")
        self.assertEqual(self.order()["takeProfitOnFill"], {"price": "1.0900", "timeInForce": "GTC"})
        self.submit(take_profit_price="", client_order_id="fx-tp-blank")
        self.assertNotIn("takeProfitOnFill", self.order())
        self.submit(takeProfitOnFill="1.09", client_order_id="fx-tp-str")  # non-dict ignored
        self.assertNotIn("takeProfitOnFill", self.order())
        for changes, message in (
            ({"take_profit_price": "abc"}, "Invalid takeProfitOnFill"),
            ({"take_profit_price": "-1"}, "Invalid takeProfitOnFill"),
            ({"take_profit_price": "NaN"}, "Invalid takeProfitOnFill"),
            ({"take_profit_price": "1.0800"}, "wrong side of entry"),
            ({"take_profit_price": "1.0900", "units": "-20", "stop_loss_price": "1.0890"},
             "wrong side of entry"),
        ):
            with self.subTest(changes=changes):
                self.assertRejected(message, **changes)


class CancelCloseTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.calls = []
        self.client = OandaPracticeClient(armed_practice_config(self._tmp.name),
                                          transport=lambda *a: self.calls.append(a) or {"ok": 1})

    def test_cancel_and_close_paths(self):
        self.client.cancel_order("123")
        self.client.close_trade("T-9.a_b")
        self.assertEqual([(c[0], urlsplit(c[1]).path) for c in self.calls], [
            ("PUT", ACCOUNT_PATH + "/orders/123/cancel"),
            ("PUT", ACCOUNT_PATH + "/trades/T-9.a_b/close"),
        ])
        self.assertTrue(all(c[3] is None for c in self.calls))

    def test_bad_ids_refused_before_transport(self):
        for bad in (None, 12, "", "a/b", "x" * 65, "1 2"):
            with self.subTest(bad=bad):
                with self.assertRaises(OandaPracticeError):
                    self.client.cancel_order(bad)
                with self.assertRaises(OandaPracticeError):
                    self.client.close_trade(bad)
        with self.assertRaises(OandaPracticeError):
            self.client.cancel_order("..")  # ORDER_REF allows it; _allowed_path refuses ".."
        self.assertEqual(self.calls, [])

    def test_single_dot_id_currently_reaches_transport(self):
        # ORDER_REF allows "." and _allowed_path only refuses "..", so a "." id
        # builds /orders/./cancel on the practice host. Pinned as a hardening note.
        self.client.cancel_order(".")
        self.assertEqual(urlsplit(self.calls[-1][1]).path, ACCOUNT_PATH + "/orders/./cancel")


class StreamClientCoverageTests(unittest.TestCase):
    def client(self, raw=b"", error=None, **changes):
        client = OandaPracticeStreamClient(observe_config(**changes))
        opener = FakeOpener(raw, error)
        client._opener = opener
        return client, opener

    def test_repr_defaults_and_missing_credentials(self):
        client, _ = self.client()
        self.assertEqual(client._transport, client._http)
        self.assertNotIn(TOKEN, repr(client))
        self.assertIsInstance(client.clock(), datetime)
        blank = OandaPracticeStreamClient(SimpleNamespace(mode="paper"))
        self.assertIn("account_configured=False", repr(blank))
        with self.assertRaises(OandaPracticeDisabled):
            list(blank.iter_pricing(("EUR/USD",)))
        demo, opener = self.client(mode="observe")
        with self.assertRaises(OandaPracticeDisabled) as ctx:
            list(demo.iter_pricing(("EUR/USD",)))
        self.assertIn("MOMENTUM_MODE=paper", str(ctx.exception))
        self.assertEqual(opener.requests, [])

    def test_parses_newline_delimited_json_and_skips_blank_lines(self):
        raw = (b'{"type": "PRICE", "instrument": "EUR_USD", "bids": [{"price": 1.08}]}\n\n'
               b'  {"type": "HEARTBEAT"}  \n')
        client, opener = self.client(raw)
        rows = list(client.iter_pricing(("EUR/USD", "GBP/USD")))
        self.assertEqual([r["type"] for r in rows], ["PRICE", "HEARTBEAT"])
        self.assertEqual(rows[0]["bids"][0]["price"], Decimal("1.08"))
        request, timeout = opener.requests[0]
        self.assertEqual(request.get_method(), "GET")
        self.assertEqual(timeout, 12)
        self.assertEqual(parse_qs(urlsplit(request.full_url).query), {"instruments": ["EUR_USD,GBP_USD"]})
        self.assertEqual(request.get_header("Accept"), "application/octet-stream")

    def test_get_only_and_host_pinned(self):
        client, opener = self.client(b"")
        url = client.pricing_stream_url(("EUR/USD",))
        with self.assertRaises(OandaPracticeDisabled):
            client._http("POST", url, {}, None)
        with self.assertRaises(OandaPracticeDisabled):
            client._http("GET", url, {}, {"x": 1})
        with self.assertRaises(OandaHostError):
            client._http("GET", url.replace("stream-fxpractice", "stream-fxtrade"), {}, None)
        self.assertEqual(opener.requests, [])
        self.assertEqual(client._http("GET", url, {}, None), [])

    def test_transport_none_yields_nothing(self):
        client = OandaPracticeStreamClient(observe_config(), transport=lambda *a: None)
        self.assertEqual(list(client.iter_pricing(("EUR/USD",))), [])

    def test_stream_errors_are_wrapped(self):
        cases = (
            (b"x" * (MAX_RESPONSE_BYTES + 1), None, "exceeded the payload limit"),
            (b'{"a": 1, "a": 2}\n', None, "invalid JSON"),
            (b'{"a": Infinity}\n', None, "invalid JSON"),
            (b"nope\n", None, "invalid JSON"),
            (b"", http_error(503), "OANDA practice HTTP 503"),
            (b"", URLError("down"), "connection failed or timed out"),
            (b"", TimeoutError("slow"), "connection failed or timed out"),
            (b"", OandaPracticeError("HTTP redirects are not allowed for credential-bearing requests", 302),
             "redirects are not allowed"),
        )
        for raw, error, message in cases:
            client, _ = self.client(raw, error)
            with self.subTest(message=message, raw=raw[:10]), self.assertRaises(OandaPracticeError) as ctx:
                list(client.iter_pricing(("EUR/USD",)))
            self.assertIn(message, str(ctx.exception))
            self.assertNotIn(TOKEN, str(ctx.exception))

    def test_default_transport_buffers_whole_body_before_yielding(self):
        # Possible bug (not fixed here): the default stream transport reads the
        # whole response (up to 1 MB) before parsing. A real OANDA pricing
        # stream never ends, so it would block until the 12 s timeout or the
        # payload limit and then raise instead of yielding prices. Today the
        # stream client is not wired into any runtime path (tests only).
        client, opener = self.client(b'{"type": "HEARTBEAT"}\n')
        list(client.iter_pricing(("EUR/USD",)))
        response = FakeResponse(b"")
        client._opener = SimpleNamespace(open=lambda request, timeout=None: response)
        list(client.iter_pricing(("EUR/USD",)))
        self.assertEqual(response.read_sizes, [MAX_RESPONSE_BYTES + 1])
        endless = FakeOpener(error=TimeoutError("stream never closed"))
        client._opener = endless
        with self.assertRaises(OandaPracticeError) as ctx:
            next(client.iter_pricing(("EUR/USD",)))
        self.assertIn("timed out", str(ctx.exception))


class ConfigIntegrationTests(unittest.TestCase):
    def test_config_from_env_client_stays_watch_only(self):
        cfg = Config.from_env({"MOMENTUM_MODE": "paper", "OANDA_PRACTICE_API_TOKEN": TOKEN,
                               "OANDA_PRACTICE_ACCOUNT_ID": ACCOUNT})
        client = OandaPracticeClient(cfg, transport=lambda *a: self.fail("no transport for orders"))
        with self.assertRaises(OandaPracticeDisabled):
            client.close_trade("1")


if __name__ == "__main__":
    unittest.main()
