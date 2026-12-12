"""Offline edge-case tests for momentum/paper_run_logging.py (paper_runs / paper_events logger).

Tests only. No sockets, no network, no real keys, no orders:
- Every PaperRunLogger gets an in-memory fake transport, except the _http
  tests, which patch momentum.paper_run_logging.build_opener so no opener is
  ever built or opened (no urllib.Request audit event, no socket).
- Keys are fake fixtures (sb_secret_FAKE_..., an unsigned JWT-shaped string).
- Clocks are pinned. This module never submits or cancels orders; the tests
  only check what it would write to Supabase.
"""
import base64
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import Message
import json
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import uuid

from momentum import paper_run_logging as prl
from momentum.paper_run_logging import (
    MAX_REQUEST_BYTES,
    MAX_RESPONSE_BYTES,
    DisabledPaperRunLogger,
    PaperRunLogger,
    PaperRunLoggingError,
    create_paper_run_logger,
)

OWNER = "9d59c43f-1d43-494e-afd9-1f73edabb444"
OTHER_OWNER = "11111111-2222-4333-8444-555555555555"
NOW = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)
SECRET = "sb_secret_FAKE_TEST_ONLY"


def _b64(obj_bytes):
    return base64.urlsafe_b64encode(obj_bytes).decode().rstrip("=")


def fake_jwt(claims_bytes):
    """Unsigned JWT-shaped fixture; never a real key."""
    return _b64(b'{"alg":"none"}') + "." + _b64(claims_bytes) + ".FAKEsig"


LEGACY_SERVICE = fake_jwt(b'{"role":"service_role","iss":"fake-test-only"}')


@dataclass
class FakeConfig:
    mode: str = "paper"
    supabase_url: object = "https://project.supabase.co"
    supabase_service_role_key: object = SECRET
    owner_user_id: object = OWNER
    api_base_url: str = ""
    alpaca_base_url: str = ""


def table_of(url):
    return urlsplit(url).path.rsplit("/", 1)[-1]


def query_of(url):
    return {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}


class FakeStore:
    """In-memory Supabase stand-in. Overrides let a test change one reply."""

    def __init__(self):
        self.calls = []
        self.overrides = {}

    def __call__(self, method, url, headers, payload):
        self.calls.append((method, url, dict(headers), deepcopy(payload)))
        table = table_of(url)
        override = self.overrides.get((method, table))
        if override is not None:
            return override(payload, url) if callable(override) else override
        if method == "POST" and table == "paper_runs":
            return [dict(payload)]
        if method == "POST" and table == "paper_events":
            return [payload] if isinstance(payload, dict) else None
        if method == "PATCH":
            row_id = query_of(url)["id"].removeprefix("eq.")
            return [{"id": row_id, "mode": "paper", **payload}]
        if method == "GET":
            return []
        raise AssertionError(method + " " + url)

    def of(self, method, table):
        return [c for c in self.calls if c[0] == method and table_of(c[1]) == table]


class Response:
    def __init__(self, body, *, content_type="application/json", status=200):
        self.body, self.status = body, status
        self.headers = Message()
        self.headers["Content-Type"] = content_type

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit):
        return self.body[:limit]


def make(store=None, config=None, clock=None):
    store = store if store is not None else FakeStore()
    logger = PaperRunLogger(config or FakeConfig(), transport=store, clock=clock or (lambda: NOW))
    return logger, store


def started(store=None):
    logger, store = make(store)
    logger.start_run(run_key="paper-day:inst-1", strategy_version="liquid_large_cap_iex_v2")
    store.calls.clear()
    return logger, store


class HelperTests(unittest.TestCase):
    def test_uuid_requires_canonical_lowercase_string(self):
        self.assertEqual(prl._uuid(OWNER), OWNER)
        # Upper case is accepted and normalized to the lower-case canonical form.
        self.assertEqual(prl._uuid(OWNER.upper()), OWNER)
        hex32 = OWNER.replace("-", "")
        for bad in (None, 123, "", "x" * 36, "urn:" + hex32, hex32[:12] + "-" + hex32[12:16] + "-"
                    + hex32[16:20] + "-" + hex32[20:24] + "-" + hex32[24:], OWNER[:-1], OWNER + "0"):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                prl._uuid(bad)
            self.assertEqual(str(caught.exception), "A canonical UUID is required")

    def test_time_requires_aware_timestamp_and_returns_utc(self):
        self.assertEqual(prl._time("2026-12-11T15:00:00Z"), NOW)
        self.assertEqual(prl._time("2026-12-11T09:00:00-06:00"), NOW)
        self.assertEqual(prl._time(NOW.astimezone(timezone(timedelta(hours=-6)))).tzinfo, timezone.utc)
        for bad in (datetime(2026, 12, 11, 15, 0), "2026-12-11T15:00:00", "not a time",
                    "2026-12-11T15:00:00Z" + " " * 60, 1765465200, None):
            with self.subTest(bad=bad), self.assertRaises(ValueError) as caught:
                prl._time(bad)
            self.assertEqual(str(caught.exception), "A timezone-aware timestamp is required")

    def test_stamp_is_microsecond_z(self):
        self.assertEqual(prl._stamp(NOW), "2026-12-11T15:00:00.000000Z")

    def test_unique_object_and_json_constant_guards(self):
        self.assertEqual(json.loads('{"a":1}', object_pairs_hook=prl._unique_object), {"a": 1})
        with self.assertRaisesRegex(ValueError, "Duplicate response field"):
            json.loads('{"a":1,"a":2}', object_pairs_hook=prl._unique_object)
        for constant in ("NaN", "Infinity", "-Infinity"):
            with self.subTest(constant=constant), self.assertRaisesRegex(ValueError, "Invalid JSON constant"):
                json.loads('{"a":%s}' % constant, parse_constant=prl._invalid_json_constant)

    def test_legacy_service_key_accepts_only_service_role_claims(self):
        self.assertTrue(prl._legacy_service_key(LEGACY_SERVICE))
        rejected = {
            "anon role": fake_jwt(b'{"role":"anon"}'),
            "no role": fake_jwt(b'{"sub":"x"}'),
            "claims list": fake_jwt(b'["service_role"]'),
            "duplicate role": fake_jwt(b'{"role":"anon","role":"service_role"}'),
            "nan constant": fake_jwt(b'{"role":"service_role","x":NaN}'),
            "not json": fake_jwt(b"not json at all"),
            "not utf8": fake_jwt(b"\xff\xfe\xfd"),
            "bad base64 length": "a.b.c",
            "two segments": "aaa.bbb",
            "bad chars": "a$.b.c",
            "too long": fake_jwt(b'{"role":"service_role"}') + "A" * 4096,
            "not str": None,
            "bytes": LEGACY_SERVICE.encode(),
        }
        for label, value in rejected.items():
            with self.subTest(label):
                self.assertFalse(prl._legacy_service_key(value))

    def test_json_bytes_codes_and_size_limit(self):
        self.assertEqual(prl._json_bytes({"b": 1, "a": 2}, 100, "request_too_large"), b'{"a":2,"b":1}')
        for value in ({"x": object()}, {"x": float("nan")}, {"x": {1, 2}}):
            with self.subTest(value=repr(value)):
                with self.assertRaises(PaperRunLoggingError) as req:
                    prl._json_bytes(value, 100, "request_too_large")
                self.assertEqual(req.exception.code, "request_invalid")
                with self.assertRaises(PaperRunLoggingError) as resp:
                    prl._json_bytes(value, 100, "response_too_large")
                self.assertEqual(resp.exception.code, "response_invalid")
        with self.assertRaises(PaperRunLoggingError) as caught:
            prl._json_bytes("x" * 20, 10, "response_too_large")
        self.assertEqual(caught.exception.code, "response_too_large")

    def test_error_codes_are_bounded(self):
        self.assertEqual(PaperRunLoggingError("not-a-code").code, "unavailable")
        self.assertEqual(str(PaperRunLoggingError("disabled")), PaperRunLoggingError.CODES["disabled"])

    def test_refuse_live_alpaca_hosts(self):
        for ok in (None, "", "   ", "https://paper-api.alpaca.markets", "paper-api.alpaca.markets/v2",
                   "https://data.alpaca.markets/v2", "https://project.supabase.co",
                   "http://[::1"):
            with self.subTest(ok=ok):
                self.assertIsNone(prl._refuse_live_alpaca(ok))
        for live in ("api.alpaca.markets", "https://API.Alpaca.Markets./v2", "live.alpaca.markets",
                     "https://broker-api.alpaca.markets", "wss://stream.alpaca.markets/v2",
                     # Unparseable URL: the raw text is checked and still fails closed.
                     "https://[api.alpaca.markets"):
            with self.subTest(live=live), self.assertRaises(PaperRunLoggingError) as caught:
                prl._refuse_live_alpaca(live)
            self.assertEqual(caught.exception.code, "live_host_rejected")

    def test_refuse_live_alpaca_substring_quirk_is_pinned(self):
        # Any *.alpaca.markets host containing "paper-api" passes the guard. No such
        # live host exists today; pinned so a change is deliberate.
        self.assertIsNone(prl._refuse_live_alpaca("https://x-paper-api.alpaca.markets"))


class FactoryAndConstructorTests(unittest.TestCase):
    def test_missing_owner_disables_with_one_warning(self):
        warned = []
        with self.assertLogs("momentum.paper_run_logging", "WARNING") as logs:
            logger = create_paper_run_logger(FakeConfig(owner_user_id="  "), warn_fn=lambda *a, **k: warned.append(a))
        self.assertEqual(len(logs.records), 1)
        self.assertIsInstance(logger, DisabledPaperRunLogger)
        self.assertEqual(logger.reason, "missing_owner")
        self.assertEqual(len(warned), 1)
        self.assertIn("OWNER_USER_ID", warned[0][0])
        self.assertNotIn(SECRET, warned[0][0])

    def test_factory_returns_enabled_logger_with_injected_transport(self):
        store = FakeStore()
        logger = create_paper_run_logger(FakeConfig(), transport=store, clock=lambda: NOW)
        self.assertIsInstance(logger, PaperRunLogger)
        self.assertIs(logger.transport, store)
        self.assertEqual(store.calls, [])

    def test_disabled_logger_is_a_no_op(self):
        logger = DisabledPaperRunLogger()
        self.assertFalse(logger.enabled)
        self.assertEqual(logger.reason, "missing_credentials")
        self.assertIsNone(logger.run_id)
        self.assertIsNone(logger.run_key)
        self.assertIsNone(logger.start_run(run_key="k", strategy_version="v"))
        for method in ("append_event", "log_heartbeat", "log_signal_evaluated", "log_blocker",
                       "log_paper_order", "log_trade_event", "log_scanner_picks", "close_run"):
            with self.subTest(method=method):
                self.assertIs(getattr(logger, method)(anything=1), False)

    def test_constructor_rejects_bad_supabase_urls(self):
        for url in ("http://project.supabase.co", "https://project.supabase.co:443",
                    "https://project.supabase.co/rest", "https://user:pw@project.supabase.co",
                    "https://project.supabase.co/?x=1", "https://project.supabase.co/#f",
                    "https://example.com", "https://-bad.supabase.co", "https://[::1", 12345, None):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "HTTPS project URL"):
                PaperRunLogger(FakeConfig(supabase_url=url), transport=FakeStore())

    def test_constructor_refuses_live_alpaca_in_any_url_field(self):
        for field in ("api_base_url", "alpaca_base_url"):
            with self.subTest(field=field), self.assertRaises(PaperRunLoggingError) as caught:
                PaperRunLogger(FakeConfig(**{field: "https://api.alpaca.markets"}), transport=FakeStore())
            self.assertEqual(caught.exception.code, "live_host_rejected")

    def test_constructor_rejects_non_service_keys_and_bad_owner(self):
        for key in ("sb_publishable_FAKE", fake_jwt(b'{"role":"anon"}'), "sb_secret_", None, 42):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "server-only Supabase secret"):
                PaperRunLogger(FakeConfig(supabase_service_role_key=key), transport=FakeStore())
        for owner in ("urn:" + OWNER.replace("-", ""), "not-a-uuid", None):
            with self.subTest(owner=owner), self.assertRaisesRegex(ValueError, "canonical UUID"):
                PaperRunLogger(FakeConfig(owner_user_id=owner), transport=FakeStore())
        self.assertEqual(PaperRunLogger(FakeConfig(owner_user_id=OWNER.upper()), transport=FakeStore()).owner, OWNER)

    def test_legacy_service_key_uses_bearer_header(self):
        logger, store = make(config=FakeConfig(supabase_service_role_key=LEGACY_SERVICE))
        logger.start_run(run_key="paper-day", strategy_version="v1")
        headers = store.calls[0][2]
        self.assertEqual(headers["apikey"], LEGACY_SERVICE)
        self.assertEqual(headers["Authorization"], "Bearer " + LEGACY_SERVICE)
        self.assertEqual(logger.base, "https://project.supabase.co/rest/v1/")


class HttpTests(unittest.TestCase):
    def setUp(self):
        self.logger = PaperRunLogger(FakeConfig(), clock=lambda: NOW)

    def http(self, response=None, error=None, payload=None, method="GET"):
        with patch("momentum.paper_run_logging.build_opener") as opener:
            if error is not None:
                opener.return_value.open.side_effect = error
            else:
                opener.return_value.open.return_value = response
            try:
                return self.logger._http(method, self.logger.base + "paper_runs", {"apikey": "x"}, payload)
            finally:
                self.opener = opener

    def code(self, **kwargs):
        with self.assertRaises(PaperRunLoggingError) as caught:
            self.http(**kwargs)
        return caught.exception.code

    def test_success_parses_json_and_sends_canonical_body(self):
        result = self.http(Response(b'[{"id":"a"}]'), payload={"b": 1, "a": 2}, method="POST")
        self.assertEqual(result, [{"id": "a"}])
        request = self.opener.return_value.open.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.data, b'{"a":2,"b":1}')
        self.assertEqual(self.opener.return_value.open.call_args.kwargs, {"timeout": 10})

    def test_no_payload_sends_no_body_and_empty_reply_is_none(self):
        self.assertIsNone(self.http(Response(b"")))
        self.assertIsNone(self.opener.return_value.open.call_args.args[0].data)

    def test_non_2xx_status_is_unavailable(self):
        for status in (199, 300, 404, 500):
            with self.subTest(status=status):
                self.assertEqual(self.code(response=Response(b"[]", status=status)), "unavailable")

    def test_wrong_content_type_or_bad_json_is_response_invalid(self):
        self.assertEqual(self.code(response=Response(b"[]", content_type="text/html")), "response_invalid")
        for body in (b"{not json", b'{"a":1,"a":2}', b'{"a":NaN}', b"\xff\xfe"):
            with self.subTest(body=body):
                self.assertEqual(self.code(response=Response(body)), "response_invalid")

    def test_opener_errors_never_echo_details(self):
        err = OSError("FAKE connection detail " + SECRET)
        with self.assertRaises(PaperRunLoggingError) as caught:
            self.http(error=err)
        self.assertEqual(caught.exception.code, "unavailable")
        self.assertNotIn(SECRET, str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_unserializable_request_body_is_request_invalid_before_open(self):
        self.assertEqual(self.code(response=Response(b"[]"), payload={"x": object()}), "request_invalid")
        self.opener.return_value.open.assert_not_called()


class RequestValidationTests(unittest.TestCase):
    def setUp(self):
        self.logger, self.store = make()

    def code(self, *args, **kwargs):
        with self.assertRaises(PaperRunLoggingError) as caught:
            self.logger.request(*args, **kwargs)
        return caught.exception.code

    def test_only_allowed_method_table_pairs(self):
        for method, table in (("GET", "paper_events"), ("PATCH", "paper_events"), ("DELETE", "paper_runs"),
                              ("POST", "orders"), ("PUT", "paper_runs")):
            with self.subTest(method=method, table=table):
                self.assertEqual(self.code(method, table), "request_invalid")
        self.assertEqual(self.store.calls, [])

    def test_params_and_prefer_are_bounded(self):
        bad = [
            dict(params=["a"]),
            dict(params={str(i): "x" for i in range(11)}),
            dict(params={1: "x"}),
            dict(params={"": "x"}),
            dict(params={"k" * 65: "x"}),
            dict(params={"k": 1.5}),
            dict(params={"k": None}),
            dict(params={"k": "x" * 513}),
            dict(prefer=None),
            dict(prefer="x" * 129),
            dict(prefer="return=minimal\r\nX-Evil: 1"),
            dict(prefer="a\nb"),
        ]
        for kwargs in bad:
            with self.subTest(kwargs=repr(kwargs)[:60]):
                self.assertEqual(self.code("GET", "paper_runs", **kwargs), "request_invalid")
        self.assertEqual(self.store.calls, [])
        self.logger.request("GET", "paper_runs", {"k": 5, "j": "x" * 512}, prefer="p" * 128)
        self.assertEqual(len(self.store.calls), 1)

    def test_list_payload_only_for_signal_evaluated_paper_events(self):
        good = {"owner_id": OWNER, "kind": "signal_evaluated", "payload": {"mode": "paper"}}
        cases = {
            "runs table": ("POST", "paper_runs", [good]),
            "empty list": ("POST", "paper_events", []),
            "too many": ("POST", "paper_events", [good] * 251),
            "other kind": ("POST", "paper_events", [dict(good, kind="heartbeat")]),
            "payload not dict": ("POST", "paper_events", [dict(good, payload="x")]),
            "payload live": ("POST", "paper_events", [dict(good, payload={"mode": "live"})]),
            "row not dict": ("POST", "paper_events", ["x"]),
            "other owner": ("POST", "paper_events", [dict(good, owner_id=OTHER_OWNER)]),
        }
        for label, (method, table, payload) in cases.items():
            with self.subTest(label):
                self.assertEqual(self.code(method, table, None, payload), "request_invalid")
        self.assertEqual(self.store.calls, [])
        self.logger.request("POST", "paper_events", None, [good] * 250)
        self.assertEqual(len(self.store.calls), 1)

    def test_single_row_owner_and_mode_checks(self):
        self.assertEqual(self.code("POST", "paper_runs", None, "row"), "request_invalid")
        self.assertEqual(self.code("POST", "paper_runs", None, {"owner_id": OTHER_OWNER}), "request_invalid")
        self.assertEqual(self.code("POST", "paper_runs", None, {"owner_id": OWNER, "mode": "live"}), "mode_rejected")
        self.assertEqual(self.store.calls, [])

    def test_request_and_response_size_limits(self):
        big = {"owner_id": OWNER, "blob": "x" * MAX_REQUEST_BYTES}
        self.assertEqual(self.code("POST", "paper_runs", None, big), "request_too_large")
        self.assertEqual(self.store.calls, [])
        self.store.overrides[("GET", "paper_runs")] = ["x" * MAX_RESPONSE_BYTES]
        self.assertEqual(self.code("GET", "paper_runs"), "response_too_large")
        self.store.overrides[("GET", "paper_runs")] = lambda p, u: [{"x": float("nan")}]
        self.assertEqual(self.code("GET", "paper_runs"), "response_invalid")

    def test_query_string_and_headers(self):
        self.logger.request("GET", "paper_runs", {"id": "eq.1", "select": "id"})
        method, url, headers, payload = self.store.calls[0]
        self.assertEqual(url, "https://project.supabase.co/rest/v1/paper_runs?id=eq.1&select=id")
        self.assertEqual(headers["Prefer"], "return=minimal")
        self.assertNotIn("Authorization", headers)
        self.store.calls.clear()
        self.logger.request("GET", "paper_runs")
        self.assertEqual(self.store.calls[0][1], "https://project.supabase.co/rest/v1/paper_runs")


class StartRunTests(unittest.TestCase):
    def test_argument_bounds(self):
        logger, store = make()
        bad = [
            dict(run_key=""), dict(run_key="k" * 161), dict(run_key=7),
            dict(strategy_version=""), dict(strategy_version="v" * 129), dict(strategy_version=None),
            dict(watchlist="AAPL"), dict(watchlist=["S%d" % i for i in range(11)]), dict(watchlist={"AAPL"}),
            dict(config_hash=123), dict(config_hash="h" * 129),
        ]
        for extra in bad:
            kwargs = dict(run_key="paper-day", strategy_version="v1", **{})
            kwargs.update(extra)
            with self.subTest(extra=repr(extra)[:50]), self.assertRaises(ValueError):
                logger.start_run(**kwargs)
        self.assertEqual(store.calls, [])

    def test_none_watchlist_and_summary_cannot_enable_live(self):
        logger, store = make()
        run_id = logger.start_run(
            run_key="paper-day", strategy_version="v1", watchlist=None, config_hash="h" * 128,
            summary={"mode": "live", "execution_enabled": True, "live_execution_supported": True,
                     "status": "done", "observation_only": False, "runtime": "observe"},
        )
        row = store.of("POST", "paper_runs")[0][3]
        self.assertEqual(row["mode"], "paper")
        self.assertEqual(row["summary"], {
            "watchlist": [], "config_hash": "h" * 128, "status": "running", "observation_only": True,
            "execution_enabled": False, "live_execution_supported": False, "runtime": "observe"})
        self.assertEqual(run_id, str(uuid.uuid5(uuid.NAMESPACE_URL, OWNER + ":paper_run:paper-day")))
        self.assertIsNone(row["completed_at"])

    def test_empty_or_none_reply_keeps_deterministic_id(self):
        for reply in (None, []):
            with self.subTest(reply=reply):
                store = FakeStore()
                store.overrides[("POST", "paper_runs")] = lambda p, u, r=reply: r
                logger, _ = make(store)
                run_id = logger.start_run(run_key="paper-day", strategy_version="v1", watchlist=("AAPL",))
                self.assertEqual(run_id, str(uuid.uuid5(uuid.NAMESPACE_URL, OWNER + ":paper_run:paper-day")))
                self.assertEqual(logger.run_id, run_id)
                self.assertEqual(len(store.of("POST", "paper_events")), 1)

    def test_existing_row_id_is_reused(self):
        existing = "0b0b0b0b-0b0b-4b0b-8b0b-0b0b0b0b0b0b"
        store = FakeStore()
        store.overrides[("POST", "paper_runs")] = [{"id": existing, "mode": "paper"}]
        logger, _ = make(store)
        self.assertEqual(logger.start_run(run_key="paper-day", strategy_version="v1"), existing)
        self.assertEqual(store.of("POST", "paper_events")[0][3]["run_id"], existing)

    def test_invalid_replies_fail_closed_without_active_run(self):
        replies = {
            "live row": [{"id": OWNER, "mode": "live"}],
            "row not dict": ["x"],
            "dict not list": {"id": OWNER, "mode": "paper"},
            "string": "ok",
        }
        for label, reply in replies.items():
            with self.subTest(label):
                store = FakeStore()
                store.overrides[("POST", "paper_runs")] = reply
                logger, _ = make(store)
                with self.assertRaises(PaperRunLoggingError) as caught:
                    logger.start_run(run_key="paper-day", strategy_version="v1")
                self.assertEqual(caught.exception.code, "response_invalid")
                self.assertIsNone(logger.run_id)
                self.assertEqual(store.of("POST", "paper_events"), [])

    def test_non_canonical_row_id_raises_value_error(self):
        store = FakeStore()
        store.overrides[("POST", "paper_runs")] = [{"id": "urn:" + OWNER.replace("-", ""), "mode": "paper"}]
        logger, _ = make(store)
        with self.assertRaises(ValueError):
            logger.start_run(run_key="paper-day", strategy_version="v1")
        self.assertIsNone(logger.run_id)


class EventTests(unittest.TestCase):
    def test_append_event_requires_active_run(self):
        logger, store = make()
        with self.assertRaises(PaperRunLoggingError) as caught:
            logger.append_event(event_key="k", kind="heartbeat")
        self.assertEqual(caught.exception.code, "no_active_run")
        self.assertEqual(store.calls, [])

    def test_event_row_validation(self):
        logger, store = started()
        for kwargs, exc in (
            (dict(event_key="", kind="heartbeat"), ValueError),
            (dict(event_key="k" * 201, kind="heartbeat"), ValueError),
            (dict(event_key=None, kind="heartbeat"), ValueError),
            (dict(event_key="k", kind="order_submit"), ValueError),
            (dict(event_key="k", kind="heartbeat", payload=["x"]), ValueError),
            (dict(event_key="k", kind="heartbeat", payload="x"), ValueError),
        ):
            with self.subTest(kwargs=repr(kwargs)[:60]), self.assertRaises(exc):
                logger.append_event(**kwargs)
        with self.assertRaises(PaperRunLoggingError) as caught:
            logger.append_event(event_key="k", kind="heartbeat", payload={"mode": "live"})
        self.assertEqual(caught.exception.code, "mode_rejected")
        self.assertEqual(store.calls, [])

    def test_payload_defaults_and_order_flags_stripped(self):
        logger, store = started()
        self.assertTrue(logger.append_event(event_key="k1", kind="heartbeat"))
        self.assertEqual(store.calls[-1][3]["payload"], {"mode": "paper"})
        caller = {"place_order": True, "submit_order": {"qty": 1}, "x": 1}
        logger.append_event(event_key="k2", kind="heartbeat", payload=caller,
                            occurred_at="2026-12-11T09:00:00-06:00")
        row = store.calls[-1][3]
        self.assertEqual(row["payload"], {"x": 1, "mode": "paper"})
        self.assertEqual(caller, {"place_order": True, "submit_order": {"qty": 1}, "x": 1})
        self.assertEqual(row["occurred_at"], "2026-12-11T15:00:00.000000Z")
        self.assertEqual(row["received_at"], "2026-12-11T15:00:00.000000Z")
        self.assertEqual(row["id"], str(uuid.uuid5(uuid.NAMESPACE_URL, OWNER + ":paper_event:k2")))

    def test_event_reply_shapes(self):
        for reply in (None, [], [{"id": "x"}]):
            with self.subTest(reply=reply):
                store = FakeStore()
                logger, _ = started(store)
                store.overrides[("POST", "paper_events")] = lambda p, u, r=reply: r
                self.assertTrue(logger.append_event(event_key="k", kind="heartbeat"))
        for reply in ([{"id": 1}, {"id": 2}], {"id": "x"}, "ok"):
            with self.subTest(reply=reply):
                store = FakeStore()
                logger, _ = started(store)
                store.overrides[("POST", "paper_events")] = lambda p, u, r=reply: r
                with self.assertRaises(PaperRunLoggingError) as caught:
                    logger.append_event(event_key="k", kind="heartbeat")
                self.assertEqual(caught.exception.code, "response_invalid")

    def test_trade_event_kind_and_key_truncation(self):
        logger, store = started()
        with self.assertRaises(ValueError):
            logger.log_trade_event("paper_order", payload={}, event_key="k")
        logger.log_trade_event("entry", payload=None, event_key="e" * 300)
        row = store.calls[-1][3]
        self.assertEqual(row["event_key"], "e" * 200)
        self.assertEqual(row["payload"], {"mode": "paper", "placed_by_logger": False})

    def test_blocker_unknown_reason_maps_to_other(self):
        logger, store = started()
        logger.log_blocker("something_new", detail="d")
        row = store.calls[-1][3]
        self.assertEqual(row["payload"], {"reason": "other", "detail": "d", "mode": "paper"})
        self.assertEqual(row["event_key"], "blocker:paper-day:inst-1:other:2026-12-11T15:00:00.000000Z")


class CandleBatchTests(unittest.TestCase):
    BATCH = "abababab-abab-4bab-8bab-abababababab"

    def decision(self, minute):
        return {"symbol": "AAPL", "accepted": False, "bar_end": "2026-12-11T15:%02d:00Z" % minute}

    def test_batch_writes_one_owner_bound_request(self):
        logger, store = started()
        self.assertIsNone(logger.log_candle_decisions(
            batch_id=self.BATCH, offset=3, profile="liquid_large_cap_iex_v2",
            decisions=[self.decision(1), self.decision(2)]))
        self.assertEqual(len(store.calls), 1)
        method, url, headers, rows = store.calls[0]
        self.assertEqual((method, table_of(url)), ("POST", "paper_events"))
        self.assertEqual(headers["Prefer"], "resolution=ignore-duplicates,return=minimal")
        self.assertEqual([r["event_key"] for r in rows],
                         ["candle:%s:3" % self.BATCH, "candle:%s:4" % self.BATCH])
        self.assertEqual({r["kind"] for r in rows}, {"signal_evaluated"})
        self.assertEqual(rows[1]["occurred_at"], "2026-12-11T15:02:00.000000Z")
        self.assertEqual(rows[0]["payload"]["strategy_version"], "liquid_large_cap_iex_v2")
        self.assertEqual(rows[0]["payload"]["mode"], "paper")

    def test_batch_bounds(self):
        logger, store = started()
        for kwargs in (dict(decisions=[]), dict(decisions=[self.decision(1)] * 251),
                       dict(offset=-1), dict(offset=True), dict(offset=1.0)):
            args = dict(batch_id=self.BATCH, offset=0, profile="p", decisions=[self.decision(1)])
            args.update(kwargs)
            with self.subTest(kwargs=repr(kwargs)[:40]), self.assertRaisesRegex(ValueError, "Invalid candle batch"):
                logger.log_candle_decisions(**args)
        with self.assertRaisesRegex(ValueError, "canonical UUID"):
            logger.log_candle_decisions(batch_id="nope", offset=0, profile="p", decisions=[self.decision(1)])
        self.assertEqual(store.calls, [])

    def test_batch_requires_run_and_minimal_reply(self):
        logger, _ = make()
        with self.assertRaises(PaperRunLoggingError):
            logger.log_candle_decisions(batch_id=self.BATCH, offset=0, profile="p", decisions=[self.decision(1)])
        store = FakeStore()
        logger, _ = started(store)
        store.overrides[("POST", "paper_events")] = [{"id": "x"}]
        with self.assertRaises(PaperRunLoggingError) as caught:
            logger.log_candle_decisions(batch_id=self.BATCH, offset=0, profile="p", decisions=[self.decision(1)])
        self.assertEqual(caught.exception.code, "response_invalid")


class ScannerPicksTests(unittest.TestCase):
    def test_requires_active_run(self):
        logger, store = make()
        with self.assertRaises(PaperRunLoggingError) as caught:
            logger.log_scanner_picks(payload={})
        self.assertEqual(caught.exception.code, "no_active_run")

    def test_strips_news_text_and_forces_paper(self):
        logger, store = started()
        payload = {
            "mode": "live", "catalyst": "FAKE news", "headline": "FAKE headline",
            "scanned_at": "2026-12-11T14:59:00Z",
            "picks": [{"symbol": "ABC", "score": 3, "catalyst": "c", "headline": "h"}, "XYZ"],
        }
        self.assertTrue(logger.log_scanner_picks(payload=payload))
        row = store.calls[-1][3]
        self.assertEqual(row["kind"], "scanner_picks")
        self.assertEqual(row["event_key"], "scanner-picks:paper-day:inst-1:2026-12-11T14:59:00Z")
        self.assertEqual(row["payload"], {"mode": "paper", "scanned_at": "2026-12-11T14:59:00Z",
                                          "picks": [{"symbol": "ABC", "score": 3}, "XYZ"]})
        # Shallow copy: the caller's top-level dict keeps its keys, but nested
        # pick dicts are edited in place (pinned, not fixed).
        self.assertEqual(payload["mode"], "live")
        self.assertIn("headline", payload)
        self.assertEqual(payload["picks"][0], {"symbol": "ABC", "score": 3})

    def test_key_falls_back_to_clock_and_is_truncated(self):
        logger, store = started()
        logger.log_scanner_picks(payload=None)
        row = store.calls[-1][3]
        self.assertEqual(row["event_key"], "scanner-picks:paper-day:inst-1:2026-12-11T15:00:00.000000Z")
        self.assertEqual(row["payload"], {"mode": "paper"})
        logger.log_scanner_picks(payload={"picks": None}, event_key="s" * 250,
                                 occurred_at="2026-12-11T14:00:00Z")
        row = store.calls[-1][3]
        self.assertEqual(row["event_key"], "s" * 200)
        self.assertEqual(row["occurred_at"], "2026-12-11T14:00:00.000000Z")


class CloseRunTests(unittest.TestCase):
    def test_close_requires_run_and_bounded_status(self):
        logger, store = make()
        with self.assertRaises(PaperRunLoggingError) as caught:
            logger.close_run()
        self.assertEqual(caught.exception.code, "no_active_run")
        logger, store = started()
        for status in ("", "s" * 65, None, 3):
            with self.subTest(status=status), self.assertRaisesRegex(ValueError, "bounded status"):
                logger.close_run(status=status)
        with self.assertRaisesRegex(ValueError, "cannot precede"):
            logger.close_run(completed_at=NOW - timedelta(seconds=1))
        self.assertEqual(store.calls, [])
        self.assertIsNotNone(logger.run_id)

    def test_end_event_failure_still_patches_run(self):
        store = FakeStore()
        logger, _ = started(store)
        run_id = logger.run_id

        def fail(payload, url):
            raise RuntimeError("FAKE outage")

        store.overrides[("POST", "paper_events")] = fail
        self.assertEqual(logger.close_run(status="completed"), run_id)
        self.assertEqual(len(store.of("POST", "paper_events")), 1)
        patches = store.of("PATCH", "paper_runs")
        self.assertEqual(len(patches), 1)
        self.assertEqual(query_of(patches[0][1])["completed_at"], "is.null")
        self.assertIsNone(logger.run_id)

    def test_already_closed_reply_is_quiet(self):
        store = FakeStore()
        logger, _ = started(store)
        store.overrides[("PATCH", "paper_runs")] = []
        self.assertIsNotNone(logger.close_run())
        self.assertIsNone(logger.run_id)

    def test_invalid_patch_replies_fail_closed_and_keep_run(self):
        replies = {
            "none": None,
            "dict": {"id": "x"},
            "two rows": [{}, {}],
            "row not dict": ["x"],
            "live mode": lambda p, u: [{"id": query_of(u)["id"][3:], "mode": "live"}],
            "other id": [{"id": OTHER_OWNER, "mode": "paper"}],
        }
        for label, reply in replies.items():
            with self.subTest(label):
                store = FakeStore()
                logger, _ = started(store)
                store.overrides[("PATCH", "paper_runs")] = reply if reply is not None else (lambda p, u: None)
                with self.assertRaises(PaperRunLoggingError) as caught:
                    logger.close_run()
                self.assertEqual(caught.exception.code, "response_invalid")
                self.assertIsNotNone(logger.run_id)


class InterruptedRunTests(unittest.TestCase):
    def row(self, key, **overrides):
        base = {
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, key)), "owner_id": OWNER, "run_key": key, "mode": "paper",
            "strategy_version": "liquid_large_cap_iex_v2", "completed_at": None,
            "started_at": "2026-12-11T14:00:00Z",
            "summary": {"watchlist": ["AAPL"], "config_hash": "h", "runtime": "observe",
                        "instance_id": "old", "secret_note": "drop me"},
        }
        base.update(overrides)
        return base

    def test_no_previous_instances_makes_no_request(self):
        logger, store = make()
        for previous in (None, (), set()):
            self.assertIsNone(logger.close_interrupted_runs(previous, completed_at=NOW))
        self.assertEqual(store.calls, [])

    def test_non_list_reply_is_response_invalid(self):
        for reply in ({"rows": []}, None, "x"):
            with self.subTest(reply=reply):
                store = FakeStore()
                store.overrides[("GET", "paper_runs")] = lambda p, u, r=reply: r
                logger, _ = make(store)
                with self.assertRaises(PaperRunLoggingError) as caught:
                    logger.close_interrupted_runs({"old"}, completed_at=NOW)
                self.assertEqual(caught.exception.code, "response_invalid")

    def test_only_matching_rows_from_previous_instances_are_closed(self):
        target = self.row("paper-2026-12-11:old")
        rows = [
            target,
            "not a row",
            self.row("observe-2026-12-11:old"),
            self.row("paper-2026-12-11:current"),
            self.row("paper-2026-12-11:old", run_key=None),
            self.row("paper-a:old", owner_id=OTHER_OWNER),
            self.row("paper-b:old", mode="live"),
            self.row("paper-c:old", completed_at="2026-12-11T14:30:00Z"),
            self.row("paper-d:old", started_at="2026-12-11T15:00:00Z"),
            self.row("paper-e:old", started_at="2026-12-11T16:00:00Z"),
        ]
        store = FakeStore()
        store.overrides[("GET", "paper_runs")] = rows
        logger, _ = make(store)
        logger.close_interrupted_runs({"old"}, completed_at="2026-12-11T09:00:00-06:00")
        get_query = query_of(store.of("GET", "paper_runs")[0][1])
        self.assertEqual(get_query["started_at"], "lt.2026-12-11T15:00:00.000000Z")
        self.assertEqual(get_query["owner_id"], "eq." + OWNER)
        patches = store.of("PATCH", "paper_runs")
        self.assertEqual(len(patches), 1)
        self.assertEqual(query_of(patches[0][1])["id"], "eq." + target["id"])
        self.assertEqual(patches[0][3]["summary"], {
            "watchlist": ["AAPL"], "config_hash": "h", "runtime": "observe", "instance_id": "old",
            "status": "interrupted", "strategy_version": "liquid_large_cap_iex_v2",
            "observation_only": True, "execution_enabled": False, "live_execution_supported": False})
        events = store.of("POST", "paper_events")
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][3]["event_key"], "session-ended:paper-2026-12-11:old:interrupted")
        self.assertEqual(events[0][3]["run_id"], target["id"])

    def test_summary_not_a_dict_is_rebuilt(self):
        store = FakeStore()
        store.overrides[("GET", "paper_runs")] = [self.row("paper-x:old", summary="garbled")]
        logger, _ = make(store)
        logger.close_interrupted_runs(["old"], completed_at=NOW)
        summary = store.of("PATCH", "paper_runs")[0][3]["summary"]
        self.assertEqual(summary["status"], "interrupted")
        self.assertNotIn("watchlist", summary)


if __name__ == "__main__":
    unittest.main()
