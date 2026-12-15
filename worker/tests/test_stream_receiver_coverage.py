"""Offline coverage tests for momentum/stream_receiver.py (read-only Alpaca receiver).

PAPER / OBSERVE ONLY. No sockets, no websocket package, no keys, no orders:
- connect is always a fake factory returning an in-memory socket (or a fake
  ``websockets.asyncio.client`` module is injected into sys.modules);
- coroutines are driven without an asyncio event loop (a selector loop needs
  socket.socketpair(), which run_kernel_offline.py blocks), exactly like
  tests/test_stream_receiver.py; run_sync() fails loudly if a coroutine would
  really suspend;
- the clock is a fixed counter.

Surprising behaviors are pinned (not fixed) and listed in worker/COVERAGE.md.
"""
import json
import os
import sys
import types
import unittest
from unittest.mock import patch

from momentum import stream_receiver
from momentum.stream_receiver import (
    ENDPOINTS,
    STOCKS_FEED,
    _safe_connect,
    observe_stream,
    stocks_endpoint_is_iex,
)

CREDS = {"ALPACA_API_KEY": "synthetic-key", "ALPACA_SECRET_KEY": "synthetic-secret"}
AUTH_OK = [{"T": "success", "msg": "authenticated"}]
TRADE = {"T": "t", "S": "AAPL", "p": 100.5, "t": "2026-10-20T14:00:00Z"}


class ScriptedSocket:
    """In-memory socket: returns scripted raw replies in order, records sends."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self.entered = 0
        self.exited = []

    async def __aenter__(self):
        self.entered += 1
        return self

    async def __aexit__(self, *exc):
        self.exited.append(exc[0])
        return False

    async def send(self, msg):
        self.sent.append(json.loads(msg))

    async def recv(self):
        if not self.replies:
            raise AssertionError("script exhausted")
        reply = self.replies.pop(0)
        return reply if isinstance(reply, (str, bytes)) else json.dumps(reply)


class RecordingConnect:
    def __init__(self, sock):
        self.sock = sock
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.sock


def counter_clock(start=1_000_000_000, step=2_500_000):
    state = {"now": start - step}

    def clock():
        state["now"] += step
        return state["now"]

    return clock


def run_sync(coro, timeouts=None):
    """Run a never-suspending coroutine to completion without an event loop."""

    async def wait_for(aw, timeout=None):
        if timeouts is not None:
            timeouts.append(timeout)
        return await aw

    with patch("momentum.stream_receiver.asyncio.wait_for", wait_for):
        try:
            coro.send(None)
        except StopIteration as done:
            return done.value
        coro.close()
    raise AssertionError("coroutine suspended; tests must not perform real I/O")


def observe(market="stocks", symbols=("AAPL",), replies=None, *, sink=None, **kwargs):
    sock = ScriptedSocket(replies if replies is not None else [AUTH_OK, [TRADE]])
    connect = kwargs.pop("connect", None) or RecordingConnect(sock)
    seen = sink if sink is not None else []
    with patch.dict(os.environ, CREDS):
        result = run_sync(observe_stream(
            market, list(symbols) if isinstance(symbols, tuple) else symbols,
            lambda event, timings: seen.append((event, timings)),
            connect=connect, **kwargs,
        ), kwargs.pop("timeouts", None))
    return result, sock, connect, seen


def fake_websockets_modules():
    """A stand-in websockets.asyncio.client with an inert connect factory."""

    class FakeConnect:
        def __init__(self, uri, **kwargs):
            self.uri = uri
            self.kwargs = kwargs

        def process_redirect(self, exc):  # pragma: no cover - always overridden
            raise AssertionError("base redirect handler must not be used")

    root = types.ModuleType("websockets")
    sub = types.ModuleType("websockets.asyncio")
    client = types.ModuleType("websockets.asyncio.client")
    client.connect = FakeConnect
    root.asyncio = sub
    sub.client = client
    return FakeConnect, {
        "websockets": root,
        "websockets.asyncio": sub,
        "websockets.asyncio.client": client,
    }


class SafeConnectTests(unittest.TestCase):
    def test_subclasses_installed_connect_and_returns_redirect_exception(self):
        base, modules = fake_websockets_modules()
        with patch.dict(sys.modules, modules):
            factory = _safe_connect()
        self.assertTrue(issubclass(factory, base))
        self.assertIsNot(factory, base)
        self.assertEqual(factory.__name__, "RejectRedirectingConnect")
        conn = factory("wss://stream.data.alpaca.markets/v2/iex", open_timeout=10)
        redirect = RuntimeError("302 to wss://attacker.example/")
        # Returned, not followed: websockets raises the original exception.
        self.assertIs(conn.process_redirect(redirect), redirect)
        self.assertEqual(conn.uri, ENDPOINTS["stocks"])

    def test_each_call_builds_a_fresh_class(self):
        _, modules = fake_websockets_modules()
        with patch.dict(sys.modules, modules):
            self.assertIsNot(_safe_connect(), _safe_connect())

    def test_missing_websockets_package_raises_import_error(self):
        with patch.dict(sys.modules, {"websockets": None}):
            with self.assertRaises(ImportError):
                _safe_connect()

    def test_default_connect_uses_safe_factory(self):
        sock = ScriptedSocket([AUTH_OK, [TRADE]])
        calls = []

        def factory(url, **kwargs):
            calls.append((url, kwargs))
            return sock

        with patch.object(stream_receiver, "_safe_connect", return_value=factory) as safe:
            with patch.dict(os.environ, CREDS):
                result = run_sync(observe_stream("stocks", ["AAPL"], lambda *_: None,
                                                 max_messages=1))
        safe.assert_called_once_with()
        self.assertEqual(calls[0][0], ENDPOINTS["stocks"])
        self.assertEqual(result["events"], 1)

    def test_default_connect_without_websockets_fails_after_validation_before_io(self):
        # Pinned: the missing optional package surfaces as ImportError (not the
        # RuntimeError used for credentials), only once all checks have passed.
        with patch.dict(sys.modules, {"websockets": None}), patch.dict(os.environ, CREDS):
            with self.assertRaises(ImportError):
                run_sync(observe_stream("stocks", ["AAPL"], lambda *_: None, max_messages=1))
            with self.assertRaises(ValueError):
                run_sync(observe_stream("stocks", ["AAPL"], lambda *_: None, max_messages=0))


class ValidationTests(unittest.TestCase):
    def assert_refused(self, exc_type, message, *args, **kwargs):
        connect = RecordingConnect(ScriptedSocket([]))
        with patch.dict(os.environ, CREDS):
            with self.assertRaises(exc_type) as ctx:
                run_sync(observe_stream(*args, connect=connect, **kwargs))
        self.assertEqual(str(ctx.exception), message)
        self.assertEqual(connect.calls, [])

    def test_symbol_shape_refused(self):
        for symbols in (["AAPL", ""], ["X" * 33], ["AAPL", 7], [None]):
            with self.subTest(symbols=symbols):
                self.assert_refused(ValueError, "invalid symbol", "stocks", symbols,
                                    lambda *_: None, max_messages=1)

    def test_symbol_length_bounds_accepted(self):
        result, _, _, _ = observe(symbols=["A", "B" * 32], replies=[AUTH_OK, []],
                                  max_messages=1)
        self.assertEqual(result["frames"], 1)

    def test_watchlist_size_bounds(self):
        self.assert_refused(ValueError, "invalid market or watchlist", "stocks",
                            [f"S{i}" for i in range(11)], lambda *_: None)
        result, sock, _, _ = observe(symbols=[f"S{i}" for i in range(10)],
                                     replies=[AUTH_OK, []], max_messages=1)
        self.assertEqual(len(sock.sent[1]["trades"]), 10)

    def test_message_bound_refused(self):
        for bound in (0, -1, 10001):
            with self.subTest(bound=bound):
                self.assert_refused(ValueError, "invalid message bound", "stocks",
                                    ["AAPL"], lambda *_: None, max_messages=bound)

    def test_message_bound_upper_edge_accepted(self):
        # 10000 passes validation; the scripted socket then runs dry after
        # three frames, which proves the loop was entered with that bound.
        sock = ScriptedSocket([AUTH_OK, [], [], []])
        with patch.dict(os.environ, CREDS):
            with self.assertRaises(AssertionError) as ctx:
                run_sync(observe_stream("stocks", ["AAPL"], lambda *_: None,
                                        max_messages=10000, connect=RecordingConnect(sock)))
        self.assertEqual(str(ctx.exception), "script exhausted")
        self.assertEqual(sock.exited, [AssertionError])

    def test_crypto_foreign_endpoint_message(self):
        self.assert_refused(ValueError, "crypto stream must use the approved endpoint",
                            "crypto", ["BTC/USD"], lambda *_: None,
                            endpoint="wss://attacker.example/v1beta3/crypto/us")

    def test_stocks_foreign_endpoint_message(self):
        self.assert_refused(ValueError,
                            "stocks stream must use the approved free IEX endpoint",
                            "stocks", ["AAPL"], lambda *_: None,
                            endpoint=ENDPOINTS["stocks"] + "/")

    def test_explicit_approved_endpoint_accepted(self):
        for market, symbol in (("stocks", "AAPL"), ("crypto", "BTC/USD")):
            with self.subTest(market=market):
                result, _, connect, _ = observe(market, [symbol], replies=[AUTH_OK, []],
                                                max_messages=1,
                                                endpoint=ENDPOINTS[market])
                self.assertEqual(connect.calls[0][0], ENDPOINTS[market])
                self.assertEqual(result["endpoint"], ENDPOINTS[market])

    def test_defense_in_depth_iex_check(self):
        # Unreachable with the frozen ENDPOINTS; forced by patching the checker.
        with patch.object(stream_receiver, "stocks_endpoint_is_iex", return_value=False):
            self.assert_refused(ValueError, "stocks stream must use free IEX endpoint",
                                "stocks", ["AAPL"], lambda *_: None)

    def test_defense_in_depth_sip_check(self):
        # Unreachable with the frozen ENDPOINTS; forced by swapping the table.
        sip = {"stocks": ENDPOINTS["stocks"],
               "crypto": "wss://stream.data.alpaca.markets/V2/SIP"}
        with patch.object(stream_receiver, "ENDPOINTS", sip):
            self.assert_refused(ValueError, "SIP stream rejected; free IEX only",
                                "crypto", ["BTC/USD"], lambda *_: None)

    def test_credentials_checked_after_shape_and_both_required(self):
        connect = RecordingConnect(ScriptedSocket([]))
        for env in ({}, {"ALPACA_API_KEY": "k"}, {"ALPACA_SECRET_KEY": "s"},
                    {"ALPACA_API_KEY": "", "ALPACA_SECRET_KEY": "s"}):
            with self.subTest(env=sorted(env)):
                with patch.dict(os.environ, env, clear=True):
                    with self.assertRaises(RuntimeError) as ctx:
                        run_sync(observe_stream("stocks", ["AAPL"], lambda *_: None,
                                                connect=connect))
                self.assertEqual(str(ctx.exception), "missing server-side Alpaca credentials")
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                run_sync(observe_stream("stocks", [], lambda *_: None, connect=connect))
        self.assertEqual(connect.calls, [])

    def test_endpoint_helper_rejects_non_strings(self):
        for value in (None, b"wss://stream.data.alpaca.markets/v2/iex", 1):
            self.assertFalse(stocks_endpoint_is_iex(value))


class SessionTests(unittest.TestCase):
    def test_connect_options_auth_and_subscribe_payloads(self):
        timeouts = []
        sock = ScriptedSocket([AUTH_OK, [TRADE]])
        connect = RecordingConnect(sock)
        with patch.dict(os.environ, CREDS):
            run_sync(observe_stream("stocks", ["AAPL", "MSFT"], lambda *_: None,
                                    max_messages=1, connect=connect), timeouts)
        self.assertEqual(connect.calls, [(ENDPOINTS["stocks"], {
            "open_timeout": 10, "close_timeout": 5, "max_size": 1_000_000})])
        self.assertEqual(sock.sent, [
            {"action": "auth", "key": "synthetic-key", "secret": "synthetic-secret"},
            {"action": "subscribe", "trades": ["AAPL", "MSFT"], "quotes": ["AAPL", "MSFT"]},
        ])
        self.assertEqual(timeouts, [10, 15])
        self.assertEqual(sock.entered, 1)
        self.assertEqual(sock.exited, [None])

    def test_auth_reply_shapes_refused(self):
        for reply in ({"T": "success", "msg": "authenticated"},
                      [], ["success"], [{"T": "success", "msg": "connected"}],
                      [{"T": "error", "msg": "authenticated"}]):
            with self.subTest(reply=reply):
                sock = ScriptedSocket([reply])
                with patch.dict(os.environ, CREDS):
                    with self.assertRaises(RuntimeError) as ctx:
                        run_sync(observe_stream("stocks", ["AAPL"], lambda *_: None,
                                                connect=RecordingConnect(sock)))
                self.assertEqual(str(ctx.exception),
                                 "market stream authentication not confirmed")
                self.assertEqual([m["action"] for m in sock.sent], ["auth"])
                self.assertEqual(sock.exited, [RuntimeError])

    def test_auth_success_anywhere_in_list(self):
        result, _, _, _ = observe(replies=[
            [{"T": "success", "msg": "connected"}, {"T": "success", "msg": "authenticated"}],
            [TRADE]], max_messages=1)
        self.assertEqual(result["events"], 1)

    def test_auth_reply_not_json_propagates(self):
        sock = ScriptedSocket(["not json"])
        with patch.dict(os.environ, CREDS):
            with self.assertRaises(json.JSONDecodeError):
                run_sync(observe_stream("stocks", ["AAPL"], lambda *_: None,
                                        connect=RecordingConnect(sock)))

    def test_timings_and_result_shape(self):
        sink = []
        result, _, _, _ = observe(sink=sink, max_messages=1,
                                  clock_ns=counter_clock(1_000_000_000, 2_500_000))
        self.assertEqual(result, {"frames": 1, "events": 1, "market": "stocks",
                                  "feed": STOCKS_FEED, "endpoint": ENDPOINTS["stocks"]})
        event, timings = sink[0]
        self.assertEqual(event.symbol, "AAPL")
        self.assertEqual(timings, {"received_ns": 1_000_000_000,
                                   "parsed_ns": 1_002_500_000, "decode_ms": 2.5})

    def test_crypto_result_feed(self):
        frame = [{"T": "q", "S": "BTC/USD", "bp": 100, "ap": 101,
                  "t": "2026-10-20T14:00:00Z"}]
        result, sock, _, sink = observe("crypto", ["BTC/USD"], replies=[AUTH_OK, frame],
                                        max_messages=1)
        self.assertEqual(result["feed"], "crypto")
        self.assertEqual(result["endpoint"], ENDPOINTS["crypto"])
        self.assertEqual(sink[0][0].kind, "q")

    def test_frames_count_messages_not_events(self):
        frames = [
            [{"T": "subscription", "trades": ["AAPL"]}],
            [TRADE, dict(TRADE, p=101), dict(TRADE, S="MSFT")],
            [],
        ]
        result, sock, _, sink = observe(replies=[AUTH_OK] + frames, max_messages=3)
        self.assertEqual(result["frames"], 3)
        self.assertEqual(result["events"], 2)
        self.assertEqual([e.price for e, _ in sink], [100.5, 101])
        self.assertEqual(sock.replies, [])

    def test_symbol_filter_is_exact_case(self):
        result, _, _, sink = observe(symbols=["aapl"], replies=[AUTH_OK, [TRADE]],
                                     max_messages=1)
        self.assertEqual(result["events"], 0)
        self.assertEqual(sink, [])

    def test_bad_frame_propagates_and_closes(self):
        sock = ScriptedSocket([AUTH_OK, [TRADE], "{bad"])
        seen = []
        with patch.dict(os.environ, CREDS):
            with self.assertRaises(ValueError):
                run_sync(observe_stream("stocks", ["AAPL"], lambda e, t: seen.append(e),
                                        max_messages=5, connect=RecordingConnect(sock)))
        self.assertEqual(len(seen), 1)
        self.assertEqual(len(sock.exited), 1)
        self.assertTrue(issubclass(sock.exited[0], ValueError))

    def test_callback_error_propagates(self):
        def boom(event, timings):
            raise KeyError("callback")

        sock = ScriptedSocket([AUTH_OK, [TRADE]])
        with patch.dict(os.environ, CREDS):
            with self.assertRaises(KeyError):
                run_sync(observe_stream("stocks", ["AAPL"], boom, max_messages=1,
                                        connect=RecordingConnect(sock)))
        self.assertEqual(sock.exited, [KeyError])

    def test_bytes_frame_accepted(self):
        result, _, _, _ = observe(replies=[AUTH_OK, json.dumps([TRADE]).encode()],
                                  max_messages=1)
        self.assertEqual(result["events"], 1)


class PinnedBehaviorTests(unittest.TestCase):
    """Surprising but current behavior; pinned, not fixed."""

    def test_string_watchlist_is_treated_as_characters(self):
        frame = [dict(TRADE, S="A")]
        result, sock, _, sink = observe(symbols="AAPL", replies=[AUTH_OK, frame],
                                        max_messages=1)
        self.assertEqual(sock.sent[1]["trades"], "AAPL")
        self.assertEqual(result["events"], 1)  # "A" in "AAPL"

    def test_duplicate_symbols_allowed(self):
        _, sock, _, _ = observe(symbols=["AAPL", "AAPL"], replies=[AUTH_OK, []],
                                max_messages=1)
        self.assertEqual(sock.sent[1]["trades"], ["AAPL", "AAPL"])

    def test_bool_and_float_message_bounds_not_type_checked(self):
        result, _, _, _ = observe(replies=[AUTH_OK, []], max_messages=True)
        self.assertEqual(result["frames"], 1)
        # 1.5 passes the 1..10000 check and the loop reads 2 frames.
        result, _, _, _ = observe(replies=[AUTH_OK, [], []], max_messages=1.5)
        self.assertEqual(result["frames"], 2)

    def test_negative_decode_time_reported_as_is(self):
        def backwards():
            backwards.now -= 1_000_000
            return backwards.now
        backwards.now = 10_000_000
        sink = []
        observe(sink=sink, max_messages=1, clock_ns=backwards)
        self.assertEqual(sink[0][1]["decode_ms"], -1.0)

    def test_no_order_or_account_surface(self):
        public = {n for n in vars(stream_receiver) if not n.startswith("_")}
        for word in ("order", "submit", "account", "position"):
            self.assertFalse([n for n in public if word in n.lower()], word)


if __name__ == "__main__":
    unittest.main()
