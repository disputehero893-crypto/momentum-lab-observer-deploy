"""Offline coverage for momentum/__main__.py (worker CLI) gaps.

PAPER ONLY. No network, no sockets, no keys, no orders: the HTTP servers,
observation worker, paper autopilot, customer runtime and Application are
replaced with in-memory fakes; the environment is patched and cleared; the
journal lives in a temp directory. ``shutdown_signals`` is replaced with a
context manager that sets the stop event on entry, so every "wait until a
supervisor stops us" path returns at once instead of blocking. The existing
test_cli_main_coverage.py covers demo/readiness/serve/observe/preflight.
"""
from contextlib import contextmanager
import contextlib
import gzip
import runpy
import sys
import warnings
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import patch

from momentum import __main__ as cli
from momentum.config import ConfigError
from momentum.journal import Journal
from momentum.observation import ObservationError

CONTROL_TOKEN = "synthetic-control-token-not-a-credential"
ACCOUNT_UUID = "11111111-2222-4333-8444-555555555555"


class _Env:
    """Cleared environment pointing the journal and exports at a temp directory."""

    def __init__(self, **extra):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "j.sqlite3")
        self.env = {"JOURNAL_PATH": self.db_path,
                    "EXPORT_DIR": os.path.join(self.tmp.name, "exports"), **extra}

    def __enter__(self):
        self._patch = patch.dict(os.environ, self.env, clear=True)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()
        self.tmp.cleanup()


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


@contextmanager
def _immediate_stop(stop_event):
    """Stand-in for shutdown_signals: behave as if SIGTERM arrived at once."""
    stop_event.set()
    yield


class FakeServer:
    """make_server stand-in: never binds a socket."""
    server_port = 8787

    def __init__(self):
        self.calls = []

    def serve_forever(self):
        self.calls.append("serve_forever")

    def shutdown(self):
        self.calls.append("shutdown")

    def server_close(self):
        self.calls.append("server_close")


class FakeApp:
    """server.Application stand-in with a controllable open_journal()."""
    instances = []
    journal_status_after_open = "writable"
    startup_error_after_open = None

    def __init__(self, config, **kwargs):
        self.config = config
        self.kwargs = kwargs
        self.journal = object()
        self.journal_status = "unopened"
        self.startup_error = None
        self.observation_worker = None
        self.paper_worker = None
        self.opened = 0
        FakeApp.instances.append(self)

    def open_journal(self):
        self.opened += 1
        self.journal_status = FakeApp.journal_status_after_open
        self.startup_error = FakeApp.startup_error_after_open


class FakeObservationWorker:
    instances = []
    enter_error = None
    run_error = None

    def __init__(self, config, **kwargs):
        self.config = config
        self.kwargs = kwargs
        self.stop_event = threading.Event()
        self.max_cycles = "unset"
        FakeObservationWorker.instances.append(self)

    def __enter__(self):
        if FakeObservationWorker.enter_error is not None:
            raise FakeObservationWorker.enter_error
        return self

    def __exit__(self, *exc):
        return False

    def run(self, max_cycles=None):
        self.max_cycles = max_cycles
        if FakeObservationWorker.run_error is not None:
            raise FakeObservationWorker.run_error
        return 1


class FakeAutopilot:
    instances = []
    run_error = None

    def __init__(self, config, account_id=None, **kwargs):
        self.config = config
        self.account_id = account_id
        self.stop_event = threading.Event()
        self.ran = False
        self.entered = self.exited = False
        FakeAutopilot.instances.append(self)

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, *exc):
        self.exited = True
        return False

    def run(self):
        self.ran = True
        if FakeAutopilot.run_error is not None:
            raise FakeAutopilot.run_error


def _reset_fakes():
    FakeApp.instances = []
    FakeApp.journal_status_after_open = "writable"
    FakeApp.startup_error_after_open = None
    FakeObservationWorker.instances = []
    FakeObservationWorker.enter_error = None
    FakeObservationWorker.run_error = None
    FakeAutopilot.instances = []
    FakeAutopilot.run_error = None


# --- _configuration_reason -------------------------------------------------

class ConfigurationReasonTests(unittest.TestCase):
    def test_paper_host_override_maps_to_live_broker_url_refused(self):
        self.assertEqual(cli._configuration_reason(
            ConfigError("APCA_API_BASE_URL cannot override the fixed paper API host")),
            "live_broker_url_refused")

    def test_other_execution_environment_maps_to_live_broker_url_refused(self):
        self.assertEqual(cli._configuration_reason(
            ConfigError("ALPACA_PAPER_TRADE cannot enable another execution environment")),
            "live_broker_url_refused")

    def test_live_mode_maps_to_mode_not_paper(self):
        self.assertEqual(cli._configuration_reason(
            ConfigError("MOMENTUM_MODE must be demo or paper; live execution is not implemented")),
            "mode_not_paper")

    def test_anything_else_is_configuration_invalid(self):
        self.assertEqual(cli._configuration_reason(ConfigError("PORT must be numeric")),
                         "configuration_invalid")
        self.assertEqual(cli._configuration_reason(ValueError("")), "configuration_invalid")

    def test_reason_strings_still_match_config_messages(self):
        # If config.py rewords these errors the mapping silently degrades to
        # configuration_invalid; this pins the real end-to-end mapping.
        cases = {
            "live_broker_url_refused": {"APCA_API_BASE_URL": "https://api.alpaca.markets"},
            "mode_not_paper": {"MOMENTUM_MODE": "live"},
        }
        for reason, extra in cases.items():
            with self.subTest(reason=reason), _Env(**extra):
                with self.assertRaises(ConfigError) as caught:
                    cli.Config.from_env()
                self.assertEqual(cli._configuration_reason(caught.exception), reason)


# --- invalid configuration: degraded /health server ---------------------------

class FakeThreadingHTTPServer:
    instances = []
    bind_error = None

    def __init__(self, address, handler):
        if FakeThreadingHTTPServer.bind_error is not None:
            raise FakeThreadingHTTPServer.bind_error
        self.address = address
        self.handler = handler
        self.calls = []
        FakeThreadingHTTPServer.instances.append(self)

    def serve_forever(self):
        self.calls.append("serve_forever")

    def shutdown(self):
        self.calls.append("shutdown")

    def server_close(self):
        self.calls.append("server_close")


def _request(server, method, path):
    """Drive the degraded handler with an in-memory connection (no socket)."""
    raw = f"{method} {path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode()

    class FakeConnection:
        output = b""

        def makefile(self, *args, **kwargs):
            return io.BytesIO(raw)

        def sendall(self, data):
            self.output += bytes(data)

    connection = FakeConnection()
    server.handler(connection, ("127.0.0.1", 0), server)
    head, content = connection.output.split(b"\r\n\r\n", 1)
    lines = head.split(b"\r\n")
    status = int(lines[0].split(b" ", 2)[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.decode().partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, content


class DegradedConfigurationServerTests(unittest.TestCase):
    def setUp(self):
        FakeThreadingHTTPServer.instances = []
        FakeThreadingHTTPServer.bind_error = None

    def _serve(self, env, reason=None):
        out = io.StringIO()
        with patch.dict(os.environ, env, clear=True), \
                patch("http.server.ThreadingHTTPServer", FakeThreadingHTTPServer), \
                patch.object(cli, "shutdown_signals", _immediate_stop), \
                contextlib.redirect_stdout(out):
            code = (cli._serve_configuration_degraded() if reason is None
                    else cli._serve_configuration_degraded(reason))
        return code, out.getvalue(), FakeThreadingHTTPServer.instances[-1]

    def test_defaults_bind_all_interfaces_on_10000_and_stop_cleanly(self):
        code, out, server = self._serve({})
        self.assertEqual(code, 0)
        self.assertEqual(server.address, ("0.0.0.0", 10000))
        self.assertIn("listening on 0.0.0.0:10000; configuration invalid; execution disabled", out)
        self.assertEqual(server.calls[-2:], ["shutdown", "server_close"])
        self.assertIn("serve_forever", server.calls)

    def test_host_and_port_from_env(self):
        _, out, server = self._serve({"HOST": "127.0.0.1", "PORT": "8123"})
        self.assertEqual(server.address, ("127.0.0.1", 8123))
        self.assertIn("127.0.0.1:8123", out)

    def test_blank_host_and_non_numeric_port_fall_back(self):
        _, _, server = self._serve({"HOST": "", "PORT": "not-a-port"})
        self.assertEqual(server.address, ("0.0.0.0", 10000))

    def test_health_body_is_locked_and_carries_reason(self):
        _, _, server = self._serve({}, reason="live_broker_url_refused")
        status, headers, content = _request(server, "GET", "/health?x=1")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/json")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(int(headers["content-length"]), len(content))
        body = json.loads(content)
        self.assertEqual(body["status"], "degraded")
        self.assertEqual(body["execution_reason"], "live_broker_url_refused")
        self.assertEqual(body["startup_error"], "configuration_invalid")
        for key in ("execution_disabled", "execution_locked", "live_execution_locked"):
            self.assertIs(body[key], True)
        for key in ("paper_trading_enabled", "paper_execution_running",
                    "paper_execution_active", "live_execution_supported"):
            self.assertIs(body[key], False)
        self.assertEqual(body["orders_submitted"], 0)
        self.assertEqual(body["journal_status"], "unopened")
        self.assertIsNone(body["quarantined_payloads"])

    def test_default_reason_is_configuration_invalid(self):
        _, _, server = self._serve({})
        _, _, content = _request(server, "GET", "/health")
        self.assertEqual(json.loads(content)["execution_reason"], "configuration_invalid")

    def test_other_paths_get_503_with_the_same_locked_body(self):
        _, _, server = self._serve({})
        status, _, content = _request(server, "GET", "/api/state")
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(content)["status"], "degraded")

    def test_non_get_methods_are_not_implemented(self):
        # Only do_GET exists; HEAD/POST get the stdlib 501 error page.
        _, _, server = self._serve({})
        for method in ("POST", "HEAD"):
            with self.subTest(method=method):
                status, _, _ = _request(server, method, "/health")
                self.assertEqual(status, 501)

    def test_log_message_is_silent(self):
        _, _, server = self._serve({})
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            _request(server, "GET", "/health")
        self.assertEqual(err.getvalue(), "")

    def test_bind_failure_currently_propagates_out_of_main(self):
        # Possible bug (pinned, not fixed): the degraded server is entered from
        # main's `except ConfigError` handler, outside the OSError guard, so a
        # busy/invalid PORT raises instead of returning 2 or staying up.
        FakeThreadingHTTPServer.bind_error = OSError("address in use")
        with _Env(MOMENTUM_MODE="live"), \
                patch("http.server.ThreadingHTTPServer", FakeThreadingHTTPServer), \
                patch.object(cli, "shutdown_signals", _immediate_stop):
            with self.assertRaises(OSError):
                run(["serve-observe"])


class InvalidConfigurationDispatchTests(unittest.TestCase):
    def test_serve_observe_uses_default_reason(self):
        with _Env(MOMENTUM_MODE="live"), \
                patch.object(cli, "_serve_configuration_degraded", return_value=0) as degraded:
            code, _, err = run(["serve-observe"])
        self.assertEqual(code, 0)
        degraded.assert_called_once_with()
        self.assertEqual(err, "")

    def test_serve_paper_maps_the_reason(self):
        cases = {"mode_not_paper": {"MOMENTUM_MODE": "live"},
                 "live_broker_url_refused": {"APCA_API_BASE_URL": "https://api.alpaca.markets"}}
        for reason, extra in cases.items():
            with self.subTest(reason=reason), _Env(**extra), \
                    patch.object(cli, "_serve_configuration_degraded", return_value=0) as degraded:
                code, _, _ = run(["serve-paper"])
            self.assertEqual(code, 0)
            degraded.assert_called_once_with(reason)

    def test_other_commands_exit_2_without_serving(self):
        for command in (["observe", "--once"], ["paper-preflight"], ["serve-autopilot"]):
            with self.subTest(command=command[0]), _Env(MOMENTUM_MODE="live"), \
                    patch.object(cli, "_serve_configuration_degraded") as degraded:
                code, _, err = run(command)
            self.assertEqual(code, 2)
            self.assertIn("Worker stopped", err)
            degraded.assert_not_called()


# --- serve-autopilot / serve-customer-paper ------------------------------------

class AutopilotCommandTests(unittest.TestCase):
    def setUp(self):
        _reset_fakes()
        self.server = FakeServer()

    def _patches(self):
        return [patch("momentum.autopilot.PaperAutopilot", FakeAutopilot),
                patch.object(cli, "Application", FakeApp),
                patch.object(cli, "make_server", return_value=self.server)]

    def _run(self, argv, **env):
        with contextlib.ExitStack() as stack, _Env(**env):
            mocks = [stack.enter_context(p) for p in self._patches()]
            result = run(argv)
            self.make_server = mocks[2]
        return result

    def test_requires_control_token(self):
        code, out, err = self._run(["serve-autopilot", "--account-id", ACCOUNT_UUID])
        self.assertEqual(code, 2)
        self.assertIn("Autopilot requires server-side control authentication", err)
        self.assertEqual(FakeAutopilot.instances, [])
        self.make_server.assert_not_called()

    def test_serve_autopilot_runs_worker_and_stops_api(self):
        code, out, _ = self._run(["serve-autopilot", "--account-id", ACCOUNT_UUID],
                                 WORKER_CONTROL_TOKEN=CONTROL_TOKEN)
        self.assertEqual(code, 0)
        worker = FakeAutopilot.instances[0]
        self.assertEqual(worker.account_id, ACCOUNT_UUID)
        self.assertTrue(worker.ran and worker.entered and worker.exited)
        self.assertTrue(worker.stop_event.is_set())
        self.assertIn("paper autopilot service started", out)
        app = FakeApp.instances[0]
        self.assertIs(app.kwargs["autopilot"], worker)
        self.assertIsNone(app.kwargs["customer_gateway"])
        self.assertEqual(self.server.calls, ["serve_forever", "shutdown", "server_close"])

    def test_account_id_defaults_from_env_at_parse_time(self):
        code, _, _ = self._run(["serve-autopilot"], WORKER_CONTROL_TOKEN=CONTROL_TOKEN,
                               AUTOPILOT_ACCOUNT_ID=ACCOUNT_UUID)
        self.assertEqual(code, 0)
        self.assertEqual(FakeAutopilot.instances[0].account_id, ACCOUNT_UUID)

    def test_worker_error_still_shuts_down_api_and_exits_2(self):
        FakeAutopilot.run_error = RuntimeError("autopilot_reconciliation_failed")
        code, _, err = self._run(["serve-autopilot", "--account-id", ACCOUNT_UUID],
                                 WORKER_CONTROL_TOKEN=CONTROL_TOKEN)
        self.assertEqual(code, 2)
        self.assertIn("autopilot_reconciliation_failed", err)
        self.assertTrue(FakeAutopilot.instances[0].stop_event.is_set())
        self.assertEqual(self.server.calls[-2:], ["shutdown", "server_close"])

    def _customer(self, registry=None, build=None, **env):
        built = []

        def fake_build(config, **kwargs):
            built.append(kwargs)
            if build is not None:
                return build(config, **kwargs)
            worker = FakeAutopilot(config, account_id=kwargs["account_id"])
            return config, worker, "gateway-sentinel"

        extra = {"WORKER_CONTROL_TOKEN": CONTROL_TOKEN, **env}
        if registry is not None:
            extra["CUSTOMER_REVIEWED_STRATEGIES_JSON"] = registry
        with patch("momentum.customer_runtime.build_customer_paper_runtime", fake_build):
            result = self._run(["serve-customer-paper", "--account-id", ACCOUNT_UUID], **extra)
        return result, built

    def test_customer_paper_passes_registry_and_env_to_builder(self):
        (code, out, _), built = self._customer(
            registry='{"liquid-v2": true}', SUPABASE_PUBLISHABLE_KEY="sb_publishable_x",
            CUSTOMER_SETTINGS_VERSION="v-1")
        self.assertEqual(code, 0)
        self.assertEqual(built, [{"account_id": ACCOUNT_UUID, "publishable_key": "sb_publishable_x",
                                  "expected_settings_version": "v-1",
                                  "reviewed_strategy_ids": {"liquid-v2": True}}])
        app = FakeApp.instances[0]
        self.assertEqual(app.kwargs["customer_gateway"], "gateway-sentinel")
        self.assertTrue(FakeAutopilot.instances[0].ran)
        self.assertIn("paper autopilot service started", out)

    def test_customer_paper_unset_registry_is_empty_dict(self):
        (code, _, _), built = self._customer()
        self.assertEqual(code, 0)
        self.assertEqual(built[0]["reviewed_strategy_ids"], {})
        self.assertEqual(built[0]["publishable_key"], "")
        self.assertEqual(built[0]["expected_settings_version"], "")

    def test_customer_paper_rejects_bad_registries_before_building(self):
        cases = {
            "oversize": '{"a": "' + "x" * 16384 + '"}',
            "not_object": '["liquid-v2"]',
            "invalid_json": "{",
            "duplicate_key": '{"a": 1, "a": 2}',
            "nan": '{"a": NaN}',
            "unencodable": "{\udcff}",
        }
        for name, registry in cases.items():
            with self.subTest(case=name):
                _reset_fakes()
                (code, _, err), built = self._customer(registry=registry)
                self.assertEqual(code, 2)
                self.assertIn("Invalid server-reviewed customer strategy registry", err)
                self.assertEqual(built, [])
                self.assertEqual(FakeApp.instances, [])

    def test_customer_paper_registry_at_exact_limit_is_accepted(self):
        prefix = '{"a": "'
        registry = prefix + "x" * (16384 - len(prefix) - 2) + '"}'
        self.assertEqual(len(registry.encode()), 16384)
        (code, _, _), built = self._customer(registry=registry)
        self.assertEqual(code, 0)
        self.assertEqual(len(built), 1)

    def test_customer_paper_builder_refusal_exits_2(self):
        def refuse(config, **kwargs):
            raise ValueError("customer_runtime_requires_paper_auth_and_https_origin")
        (code, _, err), _ = self._customer(build=refuse)
        self.assertEqual(code, 2)
        self.assertIn("customer_runtime_requires_paper_auth_and_https_origin", err)
        self.make_server.assert_not_called()


# --- serve-observe / serve-paper degraded and failure paths ---------------------

class _ServeCommandBase:
    command = None
    degraded_prefix = None
    startup_failed = None

    def setUp(self):
        _reset_fakes()
        self.server = FakeServer()

    def _run(self, argv=None, **env):
        with _Env(**env), \
                patch.object(cli, "Application", FakeApp), \
                patch.object(cli, "make_server", return_value=self.server), \
                patch.object(cli, "shutdown_signals", _immediate_stop), \
                patch("momentum.observation.ObservationWorker", FakeObservationWorker), \
                patch("momentum.resume.control_report",
                      return_value={"enabled": False, "reason": None, "flatten_requested": False}), \
                patch("momentum.resume.config_report", return_value={"hash_status": "unset"}):
            return run(argv or [self.command])

    def assert_cleaned_up(self):
        self.assertEqual(self.server.calls[-2:], ["shutdown", "server_close"])

    def test_app_is_deferred_and_journal_opened_after_listening(self):
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        app = FakeApp.instances[0]
        self.assertEqual(app.kwargs, {"defer_journal": True})
        self.assertEqual(app.opened, 1)
        self.assertIn("listening on", out.splitlines()[0])
        self.assert_cleaned_up()

    def test_unwritable_journal_degrades_with_startup_error(self):
        FakeApp.journal_status_after_open = "read_only"
        FakeApp.startup_error_after_open = "journal_unavailable"
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(FakeApp.instances[0].startup_error, "journal_unavailable")
        self.assertIn(self.degraded_prefix + "journal_unavailable", out)
        self.assertEqual(FakeObservationWorker.instances, [])
        self.assert_cleaned_up()

    def test_unwritable_journal_without_error_uses_generic_code(self):
        FakeApp.journal_status_after_open = "unavailable"
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(FakeApp.instances[0].startup_error, "journal_not_writable")
        self.assertIn(self.degraded_prefix + "journal_not_writable", out)

    def _failure_code(self, error, at="enter"):
        if at == "enter":
            FakeObservationWorker.enter_error = error
        else:
            FakeObservationWorker.run_error = error
        code, out, err = self._run()
        self.assertEqual(code, 0, err)
        self.assert_cleaned_up()
        return FakeApp.instances[0].startup_error, out

    def test_volume_full_maps_to_grow_disk_code(self):
        code, out = self._failure_code(sqlite3.OperationalError("journal_volume_full: 0 bytes"))
        self.assertEqual(code, "journal_volume_full_grow_the_disk_or_free_space")
        self.assertIn(self.degraded_prefix + code, out)

    def test_short_single_token_observation_error_passes_through(self):
        code, _ = self._failure_code(ObservationError("paper_account_unconfirmed"))
        self.assertEqual(code, "paper_account_unconfirmed")

    def test_observation_error_with_spaces_or_too_long_is_generic(self):
        for text in ("broker said no", "x" * 121, ""):
            with self.subTest(length=len(text)):
                _reset_fakes()
                code, _ = self._failure_code(ObservationError(text))
                self.assertEqual(code, self.startup_failed)

    def test_single_token_non_observation_error_is_generic(self):
        for error in (OSError("disk_gone"), sqlite3.DatabaseError("malformed"), KeyError("x")):
            with self.subTest(error=type(error).__name__):
                _reset_fakes()
                code, _ = self._failure_code(error)
                self.assertEqual(code, self.startup_failed)

    def test_error_from_worker_run_after_bridge_start_degrades(self):
        code, _ = self._failure_code(ObservationError("broker_unreachable"), at="run")
        self.assertEqual(code, "broker_unreachable")
        worker = FakeObservationWorker.instances[0]
        self.assertTrue(worker.stop_event.is_set())  # stop bridge joined


class ServeObserveTests(_ServeCommandBase, unittest.TestCase):
    command = "serve-observe"
    degraded_prefix = "Observation degraded: "
    startup_failed = "observation_startup_failed"

    def test_success_prints_latch_and_hash_and_never_executes(self):
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        worker = FakeObservationWorker.instances[0]
        self.assertNotIn("stock_execution", worker.kwargs)
        self.assertIs(FakeApp.instances[0].observation_worker, worker)
        self.assertIsNone(FakeApp.instances[0].paper_worker)
        self.assertIn("Kill switch clear; reason=None; flatten_requested=false; paper config hash unset", out)
        self.assertIsNone(worker.max_cycles)


class ServePaperTests(_ServeCommandBase, unittest.TestCase):
    command = "serve-paper"
    degraded_prefix = "Paper runtime degraded: "
    startup_failed = "paper_runtime_startup_failed"

    def test_success_binds_paper_worker_with_stock_execution(self):
        code, out, _ = self._run()
        self.assertEqual(code, 0)
        worker = FakeObservationWorker.instances[0]
        self.assertIs(worker.kwargs["stock_execution"], True)
        app = FakeApp.instances[0]
        self.assertIs(app.observation_worker, worker)
        self.assertIs(app.paper_worker, worker)
        self.assertIn("live execution locked", out.splitlines()[0])
        self.assertIn("orders submit only when every paper gate is open", out)
        self.assertIn("paper config hash unset", out)
        self.assertIsNone(worker.max_cycles)

    def test_once_runs_a_single_cycle(self):
        code, _, _ = self._run(["serve-paper", "--once"])
        self.assertEqual(code, 0)
        self.assertEqual(FakeObservationWorker.instances[0].max_cycles, 1)

    def test_latched_kill_switch_is_reported(self):
        latch = {"enabled": True, "reason": "owner_stop", "flatten_requested": True}
        with _Env(), patch.object(cli, "Application", FakeApp), \
                patch.object(cli, "make_server", return_value=self.server), \
                patch.object(cli, "shutdown_signals", _immediate_stop), \
                patch("momentum.observation.ObservationWorker", FakeObservationWorker), \
                patch("momentum.resume.control_report", return_value=latch), \
                patch("momentum.resume.config_report", return_value={"hash_status": "mismatch"}):
            code, out, _ = run(["serve-paper"])
        self.assertEqual(code, 0)
        self.assertIn("Kill switch latched; reason=owner_stop; flatten_requested=true; "
                      "paper config hash mismatch", out)


# --- archive-journal -------------------------------------------------------------

class ArchiveJournalTests(unittest.TestCase):
    def test_archive_to_file_prints_receipt_on_stdout(self):
        with _Env() as env:
            Journal(env.db_path)
            dest = os.path.join(env.tmp.name, "archive.ndjson.gz")
            code, out, err = run(["archive-journal", "--older-than-days", "30", "--output", dest])
            self.assertEqual(code, 0, err)
            receipt = json.loads(out)
            self.assertIsInstance(receipt, dict)
            self.assertEqual(err, "")
            with gzip.open(dest, "rb") as handle:
                handle.read()

    def test_archive_to_stdout_moves_receipt_to_stderr(self):
        with _Env() as env:
            Journal(env.db_path)
            calls = []

            def fake_archive(self, destination, *, older_than_days):
                calls.append((destination, older_than_days))
                return {"archived": 0, "destination": destination}

            with patch.object(Journal, "archive_older_than", fake_archive):
                code, out, err = run(["archive-journal", "--older-than-days", "7", "--output", "-"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("-", 7)])
        self.assertEqual(out, "")
        self.assertEqual(json.loads(err), {"archived": 0, "destination": "-"})

    def test_out_of_range_days_exits_2(self):
        with _Env():
            code, out, err = run(["archive-journal", "--older-than-days", "0", "--output", "-"])
        self.assertEqual(code, 2)
        self.assertIn("older_than_days", err)
        self.assertEqual(out, "")


# --- python -m momentum entry point ------------------------------------------------

class ModuleEntryPointTests(unittest.TestCase):
    def test_run_as_main_exits_with_main_return_code(self):
        out = io.StringIO()
        with _Env(), patch.object(sys, "argv", ["momentum", "readiness"]), \
                contextlib.redirect_stdout(out), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)  # module already imported
            with self.assertRaises(SystemExit) as caught:
                runpy.run_module("momentum.__main__", run_name="__main__")
        self.assertEqual(caught.exception.code, 0)
        self.assertIsInstance(json.loads(out.getvalue()), dict)

    def test_run_as_main_config_error_exits_2(self):
        err = io.StringIO()
        with _Env(MOMENTUM_MODE="live"), patch.object(sys, "argv", ["momentum", "readiness"]), \
                contextlib.redirect_stderr(err), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            with self.assertRaises(SystemExit) as caught:
                runpy.run_module("momentum.__main__", run_name="__main__")
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("Worker stopped", err.getvalue())


if __name__ == "__main__":
    unittest.main()
