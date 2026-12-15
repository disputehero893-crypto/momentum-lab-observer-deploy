"""Offline edge-case coverage for momentum/server.py (loop item e, paper only).

No sockets, no broker, no keys, no orders: requests go through the same
in-memory fake socket as test_worker_server_surface.py, autopilot / paper
worker / customer gateway are small stubs, and the journal is a temp SQLite
file (or patched to fail at open). Nothing here can start order execution.
"""
from dataclasses import replace
import json
import sqlite3
import tempfile
import unittest
from unittest import mock

from momentum.config import Config
from momentum.customer_gateway import GatewayError
from momentum.server import Application, make_server

from test_worker_server_surface import _OfflineServer, _raw_request

TOKEN = "test-only-long-bearer-token"
ORIGIN = "https://dashboard.example"
AUTH = {"Authorization": "Bearer " + TOKEN}
JSON_AUTH = {**AUTH, "Content-Type": "application/json"}


def _insert_unreadable_completion(db_path, run_id):
    """Append (never update: events is append-only) a completion row whose payload is not JSON."""
    db = sqlite3.connect(db_path)
    try:
        with db:
            db.execute(
                "INSERT INTO events (event_id, idempotency_key, run_id, event_type, timestamp, recorded_at, payload)"
                " VALUES (?, ?, ?, 'demo_run_completed', '2026-12-13T00:00:00+00:00',"
                " '2026-12-13T00:00:00+00:00', '{not json')",
                ("evt-" + run_id, f"demo:{run_id}:complete", run_id))
    finally:
        db.close()


class _Autopilot:
    def __init__(self, state=None, raises=False):
        self._state = state or {"state": "idle", "execution_enabled": True, "entries_enabled": False,
                                "blockers": ["initial_reconciliation_pending"]}
        self.raises = raises
        self.commands = []

    def state(self):
        if self.raises:
            raise RuntimeError("autopilot down")
        return dict(self._state)

    def command(self, **payload):
        self.commands.append(payload)
        return {"accepted": False}


class _PaperWorker:
    def __init__(self, status=None, raises=False):
        self.status = status if status is not None else {
            "paper_execution_active": False, "execution_reason": "paper_gate_closed",
            "orders_submitted": 0}
        self.raises = raises
        self.calls = 0

    def execution_status(self):
        self.calls += 1
        if self.raises:
            raise RuntimeError("paper status down")
        return dict(self.status)


class _Gateway:
    """Customer gateway stub: never touches a broker; scripted answers only."""

    def __init__(self, worker=None, origin=ORIGIN, handle=None, preflight=(204, None)):
        self.worker = worker
        self.origin = origin
        self._handle = handle
        self._preflight = preflight
        self.handled = []

    def handle(self, method, path, headers, body):
        self.handled.append((method, path, body))
        if isinstance(self._handle, BaseException):
            raise self._handle
        return self._handle or (200, {"ok": True})

    def preflight(self, path, headers):
        return self._preflight


class _Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        d = self._tmp.name
        self.cfg = Config(db_path=d + "/journal.sqlite3", export_dir=d + "/exports",
                          control_token=TOKEN, cors_origin=ORIGIN)

    def tearDown(self):
        self._tmp.cleanup()

    def server(self, app=None, cfg=None):
        return make_server(cfg or self.cfg, app, address=("127.0.0.1", 0), server_class=_OfflineServer)

    @staticmethod
    def jreq(server, method, path, body=b"", headers=None):
        status, hdrs, content = _raw_request(server, method, path, body, headers)
        return status, (json.loads(content) if content else None)


class OpenJournalTests(_Base):
    def test_operational_error_other_than_full_volume_is_journal_unavailable_read_only(self):
        with mock.patch("momentum.server.Journal") as journal_cls:
            journal_cls.side_effect = sqlite3.OperationalError("disk I/O error")
            journal_cls.open_readonly.return_value = mock.sentinel.ro
            app = Application(self.cfg)
        self.assertEqual(app.startup_error, "journal_unavailable")
        self.assertIs(app.journal, mock.sentinel.ro)
        self.assertEqual(app.journal_status, "read_only")
        journal_cls.open_readonly.assert_called_once_with(self.cfg.db_path)

    def test_operational_error_without_readable_copy_is_unavailable(self):
        with mock.patch("momentum.server.Journal") as journal_cls:
            journal_cls.side_effect = sqlite3.OperationalError("journal_volume_full")
            journal_cls.open_readonly.return_value = None
            app = Application(self.cfg)
        self.assertEqual(app.startup_error, "journal_volume_full_grow_the_disk_or_free_space")
        self.assertIsNone(app.journal)
        self.assertEqual(app.journal_status, "unavailable")

    def test_os_error_leaves_no_journal_and_does_not_try_read_only(self):
        with mock.patch("momentum.server.Journal") as journal_cls:
            journal_cls.side_effect = PermissionError("no write")
            app = Application(self.cfg)
        self.assertEqual((app.startup_error, app.journal_status), ("journal_unavailable", "unavailable"))
        self.assertIsNone(app.journal)
        journal_cls.open_readonly.assert_not_called()

    def test_reopen_after_failure_clears_startup_error(self):
        with mock.patch("momentum.server.Journal", side_effect=OSError("boom")):
            app = Application(self.cfg)
        self.assertEqual(app.startup_error, "journal_unavailable")
        app.open_journal()
        self.assertIsNone(app.startup_error)
        self.assertEqual(app.journal_status, "writable")

    def test_defer_journal_leaves_it_unopened(self):
        app = Application(self.cfg, defer_journal=True)
        self.assertEqual((app.journal, app.journal_status), (None, "unopened"))


class ControlStateTests(_Base):
    def test_missing_journal_fails_closed(self):
        app = Application(self.cfg, defer_journal=True)
        self.assertEqual(app.control_state(), {"enabled": True, "flatten_requested": True,
                                               "reason": "journal_unreadable_fail_closed"})

    def test_unreadable_kill_switch_fails_closed(self):
        app = Application(self.cfg)
        for exc in (sqlite3.DatabaseError("x"), OSError("x"), ValueError("x"), TypeError("x")):
            with self.subTest(exc=type(exc).__name__), \
                    mock.patch.object(app.journal, "kill_switch", side_effect=exc):
                self.assertEqual(app.control_state()["reason"], "journal_unreadable_fail_closed")
                self.assertTrue(app.control_state()["flatten_requested"])


class HealthTests(_Base):
    def test_autopilot_running_reports_autopilot_service_without_orders(self):
        app = Application(self.cfg, autopilot=_Autopilot())
        health = app.health()
        self.assertFalse(health["execution_disabled"])
        self.assertFalse(health["execution_locked"])
        self.assertTrue(health["paper_execution_running"])
        self.assertFalse(health["paper_execution_active"])
        self.assertEqual(health["execution_reason"], "autopilot_service")
        self.assertEqual(health["orders_submitted"], 0)
        self.assertFalse(health["live_execution_supported"])
        self.assertTrue(health["live_execution_locked"])
        self.assertIsNone(health["crypto_reconciliation_status"])

    def test_autopilot_state_failure_reads_as_not_running(self):
        app = Application(self.cfg, autopilot=_Autopilot(raises=True))
        health = app.health()
        self.assertTrue(health["execution_disabled"])
        self.assertFalse(health["paper_execution_running"])

    def test_autopilot_takes_precedence_over_paper_worker(self):
        worker = _PaperWorker()
        app = Application(self.cfg, autopilot=_Autopilot(), paper_worker=worker)
        self.assertEqual(app.health()["execution_reason"], "autopilot_service")
        self.assertEqual(worker.calls, 0)

    def test_paper_status_failure_reports_unavailable_and_locked(self):
        app = Application(self.cfg, paper_worker=_PaperWorker(raises=True))
        health = app.health()
        self.assertEqual(health["execution_reason"], "paper_status_unavailable")
        self.assertTrue(health["execution_disabled"])
        self.assertTrue(health["execution_locked"])
        self.assertFalse(health["paper_execution_active"])
        self.assertEqual(health["orders_submitted"], 0)
        self.assertIsNone(health["crypto_reconciliation_status"])

    def test_paper_status_extras_and_empty_reason(self):
        status = {"paper_execution_active": True, "execution_reason": "", "orders_submitted": None,
                  "crypto_reconciliation_status": "clean",
                  "paper_account": {"id": "PA-1", "account_number": "PA0001"},
                  "day_trade_session": {"open": 1}, "stock_strategy": {"name": "x"}}
        health = Application(self.cfg, paper_worker=_PaperWorker(status)).health()
        self.assertTrue(health["paper_execution_active"])
        self.assertTrue(health["execution_locked"])
        self.assertEqual(health["execution_reason"], "paper_status_unavailable")
        self.assertEqual(health["orders_submitted"], 0)
        self.assertEqual(health["crypto_reconciliation_status"], "clean")
        self.assertEqual(health["paper_account"]["id"], "PA-1")
        self.assertEqual(health["day_trade_session"], {"open": 1})
        self.assertEqual(health["stock_strategy"], {"name": "x"})

    def test_paper_account_falls_back_to_observation_worker_copy(self):
        class Worker:
            paper_account = {"id": "PA-2"}
        app = Application(self.cfg, observation_worker=Worker())
        account = app.health()["paper_account"]
        self.assertEqual(account, {"id": "PA-2"})
        self.assertIsNot(account, Worker.paper_account)

        class NotDict:
            paper_account = "PA-3"
        self.assertIsNone(Application(self.cfg, observation_worker=NotDict()).health()["paper_account"])

    def test_writable_journal_below_disk_floor_is_degraded(self):
        app = Application(self.cfg)
        report = {**app.journal.disk_report(), "below_floor": True}
        with mock.patch.object(app.journal, "disk_report", return_value=report):
            health = app.health()
        self.assertEqual((health["status"], health["journal_status"]), ("degraded", "degraded"))

    def test_writable_journal_with_last_write_error_is_degraded_and_reported(self):
        app = Application(self.cfg)
        app.journal.last_write_error = "journal_write_failed"
        health = app.health()
        self.assertEqual(health["journal_status"], "degraded")
        self.assertEqual(health["startup_error"], "journal_write_failed")

    def test_no_journal_health_has_null_disk_and_fail_closed_latch(self):
        with mock.patch("momentum.server.Journal", side_effect=OSError("boom")):
            app = Application(self.cfg)
        health = app.health()
        self.assertEqual(health["status"], "degraded")
        self.assertIsNone(health["disk"]["free_bytes"])
        self.assertIsNone(health["quarantined_payloads"])
        self.assertTrue(health["kill_switch"]["enabled"])
        self.assertFalse(health["crypto_exits_only"])
        self.assertEqual(health["execution_reason"], "journal_unavailable")


class ReadinessAndStateTests(_Base):
    def test_serve_paper_readiness_lists_reason_as_blocker_until_active(self):
        app = Application(self.cfg, paper_worker=_PaperWorker(
            {"paper_execution_active": False, "execution_reason": None, "orders_submitted": "2",
             "crypto_reconciliation_status": "pending"}))
        ready = app.readiness()
        self.assertEqual((ready["mode"], ready["runtime"]), ("paper", "serve_paper"))
        self.assertEqual(ready["launch_blockers"], ["paper_status_unavailable"])
        self.assertEqual(ready["orders_submitted"], 2)
        self.assertEqual(ready["crypto_reconciliation_status"], "pending")
        self.assertFalse(ready["live_execution_supported"])
        self.assertTrue(ready["live_execution_locked"])
        active = Application(self.cfg, paper_worker=_PaperWorker(
            {"paper_execution_active": True, "execution_reason": "paper_gates_open"})).readiness()
        self.assertEqual(active["launch_blockers"], [])
        self.assertTrue(active["paper_execution_running"])

    def test_autopilot_readiness_default_blockers(self):
        auto = _Autopilot({"state": "paused", "execution_enabled": False})
        ready = Application(self.cfg, autopilot=auto).readiness()
        self.assertEqual(ready["runtime"], "autopilot")
        self.assertEqual(ready["launch_blockers"], ["initial_reconciliation_pending"])
        self.assertFalse(ready["paper_execution_running"])
        self.assertFalse(ready["entries_enabled"])

    def test_observation_readiness_includes_blocker_details_only_when_present(self):
        class Worker:
            def __init__(self, details):
                self.details = details

            def state(self):
                return {"paper_connected": True, "paper_reconciled": False, "running": True,
                        "latest_cycle": {"blockers": ["b1"], "blocker_details": self.details}}
        ready = Application(self.cfg, observation_worker=Worker({"b1": "why"})).readiness()
        self.assertEqual(ready["launch_blocker_details"], {"b1": "why"})
        self.assertEqual(ready["launch_blockers"][-1], "b1")
        self.assertNotIn("launch_blocker_details",
                         Application(self.cfg, observation_worker=Worker({})).readiness())

    def test_run_without_journal_is_none(self):
        self.assertIsNone(Application(self.cfg, defer_journal=True).run("demo-abc"))

    def test_state_with_autopilot_and_with_paper_worker(self):
        state = Application(self.cfg, autopilot=_Autopilot()).state()
        self.assertEqual(set(state), {"readiness", "autopilot"})
        self.assertEqual(state["autopilot"]["state"], "idle")
        body = Application(self.cfg, paper_worker=_PaperWorker()).state()
        self.assertEqual(body["paper_execution"]["execution_reason"], "paper_gate_closed")
        self.assertIn("Live execution is locked", body["paper_state_explanation"])

    def test_state_without_journal_has_no_latest_demo(self):
        body = Application(self.cfg, defer_journal=True).state()
        self.assertIsNone(body["latest_demo"])


class CustomerRouteTests(_Base):
    def app_with(self, gateway):
        return Application(self.cfg, customer_gateway=gateway)

    def test_gateway_mismatch_refused(self):
        with self.assertRaises(ValueError):
            Application(self.cfg, customer_gateway=_Gateway(worker=object()))
        with self.assertRaises(ValueError):
            Application(self.cfg, customer_gateway=_Gateway(origin="https://other.example"))

    def test_options_v1_without_gateway_is_503(self):
        status, body = self.jreq(self.server(), "OPTIONS", "/v1/bot/state", headers={"Origin": ORIGIN})
        self.assertEqual((status, body["error"]), (503, "customer_gateway_not_configured"))

    def test_options_v1_refused_preflight_passes_status_through(self):
        gw = _Gateway(preflight=(403, {"error": "origin_not_allowed"}))
        status, body = self.jreq(self.server(self.app_with(gw)), "OPTIONS", "/v1/bot/state",
                                 headers={"Origin": "https://evil.example"})
        self.assertEqual((status, body["error"]), (403, "origin_not_allowed"))

    def test_options_v1_accepted_preflight(self):
        status, hdrs, content = _raw_request(self.server(self.app_with(_Gateway())), "OPTIONS",
                                             "/v1/bot/state", headers={"Origin": ORIGIN})
        self.assertEqual((status, content), (204, b""))
        self.assertIn("X-TactiRise-Request-ID", hdrs["access-control-allow-headers"])

    def test_non_numeric_content_length_refused_before_gateway(self):
        gw = _Gateway()
        server = self.server(self.app_with(gw))
        for size in ("abc", "-1", "123456789", "１２"):
            with self.subTest(size=size):
                status, body = self.jreq(server, "POST", "/v1/bot/pause", headers={"Content-Length": size})
                self.assertEqual((status, body["error"]), (400, "invalid_content_length"))
        self.assertEqual(gw.handled, [])

    def test_oversized_body_is_413(self):
        gw = _Gateway()
        status, body = self.jreq(self.server(self.app_with(gw)), "POST", "/v1/bot/pause",
                                 headers={"Content-Length": "8193"})
        self.assertEqual((status, body["error"]), (413, "invalid_or_oversized_body"))
        self.assertEqual(gw.handled, [])

    def test_short_body_is_incomplete(self):
        gw = _Gateway()
        status, body = self.jreq(self.server(self.app_with(gw)), "POST", "/v1/bot/pause", b"{}",
                                 headers={"Content-Length": "10"})
        self.assertEqual((status, body["error"]), (400, "incomplete_body"))
        self.assertEqual(gw.handled, [])

    def test_transfer_encoding_refused(self):
        status, body = self.jreq(self.server(self.app_with(_Gateway())), "POST", "/v1/bot/pause",
                                 headers={"Transfer-Encoding": "chunked"})
        self.assertEqual((status, body["error"]), (400, "transfer_encoding_not_supported"))

    def test_gateway_error_status_and_other_failures_are_generic_400(self):
        server = self.server(self.app_with(_Gateway(handle=GatewayError("consent_required", 409))))
        self.assertEqual(self.jreq(server, "GET", "/v1/bot/state"), (409, {"error": "consent_required"}))
        for exc in (ValueError("secret detail"), OSError("socket detail")):
            with self.subTest(exc=type(exc).__name__):
                server = self.server(self.app_with(_Gateway(handle=exc)))
                self.assertEqual(self.jreq(server, "POST", "/v1/bot/pause", b"{}"),
                                 (400, {"error": "invalid_customer_request"}))

    def test_gateway_success_passes_body_through(self):
        gw = _Gateway(handle=(202, {"queued": True}))
        status, body = self.jreq(self.server(self.app_with(gw)), "POST", "/v1/bot/pause", b'{"a":1}')
        self.assertEqual((status, body), (202, {"queued": True}))
        self.assertEqual(gw.handled, [("POST", "/v1/bot/pause", b'{"a":1}')])


class OperatorRouteTests(_Base):
    def no_journal_app(self, **kwargs):
        with mock.patch("momentum.server.Journal", side_effect=OSError("boom")):
            return Application(self.cfg, **kwargs)

    def test_get_private_route_without_journal_is_503(self):
        status, body = self.jreq(self.server(self.no_journal_app()), "GET", "/api/state", headers=AUTH)
        self.assertEqual(status, 503)
        self.assertEqual(body, {"error": "journal_unavailable", "execution_disabled": True})

    def test_health_still_answers_without_journal(self):
        status, body = self.jreq(self.server(self.no_journal_app()), "GET", "/health")
        self.assertEqual((status, body["status"]), (200, "degraded"))

    def test_post_without_writable_journal_is_503_and_latches_nothing(self):
        for app in (self.no_journal_app(), Application(self.cfg)):
            if app.journal is not None:
                app.journal_status = "read_only"
            with self.subTest(status=app.journal_status):
                status, body = self.jreq(self.server(app), "POST", "/api/halt", b"{}", headers=JSON_AUTH)
                self.assertEqual((status, body["error"]), (503, "journal_not_writable"))
                self.assertFalse(body["broker_acknowledged"])
                self.assertFalse(body["positions_confirmed_flat"])
        self.assertEqual(Application(self.cfg).control_state()["enabled"], False)

    def test_autopilot_state_route(self):
        status, body = self.jreq(self.server(Application(self.cfg)), "GET", "/api/autopilot/state",
                                 headers=AUTH)
        self.assertEqual((status, body["error"]), (503, "autopilot_service_not_configured"))
        status, body = self.jreq(self.server(Application(self.cfg, autopilot=_Autopilot())), "GET",
                                 "/api/autopilot/state", headers=AUTH)
        self.assertEqual((status, body["state"]), (200, "idle"))

    def test_autopilot_command_without_autopilot_is_503(self):
        payload = json.dumps({"owner_id": "o", "action": "pause", "configuration_version": "v",
                              "request_id": "r", "consent": True})
        status, body = self.jreq(self.server(Application(self.cfg)), "POST", "/api/autopilot/commands",
                                 payload, headers=JSON_AUTH)
        self.assertEqual((status, body["error"]), (503, "autopilot_service_not_configured"))

    def test_autopilot_command_fields_checked_then_forwarded(self):
        auto = _Autopilot()
        server = self.server(Application(self.cfg, autopilot=auto))
        status, body = self.jreq(server, "POST", "/api/autopilot/commands", b'{"action":"pause"}',
                                 headers=JSON_AUTH)
        self.assertEqual((status, body["error"]), (400, "invalid_command_fields"))
        payload = {"owner_id": "o", "action": "pause", "configuration_version": "v",
                   "request_id": "r", "consent": True}
        status, body = self.jreq(server, "POST", "/api/autopilot/commands", json.dumps(payload),
                                 headers=JSON_AUTH)
        self.assertEqual((status, body), (202, {"accepted": False}))
        self.assertEqual(auto.commands, [payload])

    def test_runs_events_route_unknown_suffix_is_404(self):
        app = Application(self.cfg)
        server = self.server(app)
        status, _ = self.jreq(server, "POST", "/api/demo/run", b'{"run_id":"demo-cov13"}', headers=JSON_AUTH)
        self.assertEqual(status, 200)
        self.assertEqual(self.jreq(server, "GET", "/api/runs/demo-cov13/other", headers=AUTH)[0], 404)
        self.assertEqual(self.jreq(server, "GET", "/api/runs/demo-cov13/events/x", headers=AUTH)[0], 404)
        self.assertEqual(self.jreq(server, "GET", "/api/runs/", headers=AUTH)[0], 404)

    def test_quarantined_demo_completion_is_not_a_run(self):
        app = Application(self.cfg)
        server = self.server(app)
        _insert_unreadable_completion(self.cfg.db_path, "demo-q13")
        self.assertIsNone(app.run("demo-q13"))
        self.assertEqual(self.jreq(server, "GET", "/api/runs/demo-q13", headers=AUTH)[0], 404)

    def test_pinned_quarantined_demo_completion_breaks_run_list(self):
        """Pinned, not fixed: /api/runs indexes payload keys of every completed run.

        A demo_run_completed row whose payload is quarantined (no run_id/metrics keys)
        raises KeyError inside do_GET, which has no try/except, so a real
        ThreadingHTTPServer drops the connection with no HTTP response. Read-only
        route; no order path affected.
        """
        app = Application(self.cfg)
        server = self.server(app)
        _insert_unreadable_completion(self.cfg.db_path, "demo-q14")
        with self.assertRaises(KeyError):
            _raw_request(server, "GET", "/api/runs", headers=AUTH)

    def test_pinned_serve_paper_readiness_status_failure_is_unhandled(self):
        """Pinned, not fixed: health() turns a paper status failure into
        paper_status_unavailable, but readiness() calls execution_status() unguarded,
        so GET /api/readiness and /api/state raise inside do_GET (no response; the real server
        closes the connection). Nothing is submitted.
        """
        app = Application(self.cfg, paper_worker=_PaperWorker(raises=True))
        server = self.server(app)
        self.assertEqual(self.jreq(server, "GET", "/health")[1]["execution_reason"],
                         "paper_status_unavailable")
        for path in ("/api/readiness", "/api/state"):
            with self.subTest(path=path), self.assertRaises(RuntimeError):
                _raw_request(server, "GET", path, headers=AUTH)

    def test_cors_header_only_for_configured_origin_on_errors(self):
        server = self.server(cfg=replace(self.cfg, cors_origin=""))
        status, hdrs, _ = _raw_request(server, "GET", "/health", headers={"Origin": ORIGIN})
        self.assertEqual(status, 200)
        self.assertNotIn("access-control-allow-origin", hdrs)


if __name__ == "__main__":
    unittest.main()
