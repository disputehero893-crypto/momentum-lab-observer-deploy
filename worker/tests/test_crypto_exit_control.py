"""Paper operator authority and a narrowly validated legacy schema fallback."""
from dataclasses import replace
from datetime import timedelta
from io import BytesIO
import json
from pathlib import Path
import tempfile
import unittest
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

from momentum.crypto_execution import CryptoPaperClient, CryptoPaperError
from momentum.crypto_orphans import REPORT_EVENT, SCHEMA_MISSING, process_commands, recovery_blocks_orders
from momentum.journal import Journal
from momentum.publisher import Publisher
from momentum.resume import (CRYPTO_EXIT_EVENT, CRYPTO_EXIT_RESUME_KIND, crypto_exits_permitted,
                             resume_refusal)
from momentum.server import Application
from observer_fixtures import offline_observation_worker
from test_crypto_paper_execution import LIMIT, RecordingTransport, risk_state
from test_paper_resume import CLOUD, Cloud, NOW, OWNER, RESUME
from test_worker_observation import Fixture
from worker_fakes import armed_config


ACCOUNT = "5862734e-52a7-42d3-a4b3-a43bb847b289"
EXIT = {**RESUME, "kind": CRYPTO_EXIT_RESUME_KIND}


class ExitOnlyControlTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        config = replace(armed_config(temporary.name), crypto_paper_execution_enabled=True,
                         crypto_watchlist=("ETH/USD", "SOL/USD"), owner_user_id=OWNER)
        self.config = replace(config, paper_reviewed_config_hash=config.review_hash())
        self.journal = Journal(Path(temporary.name) / "exit.sqlite3")
        self.journal.append("paper-observation", "observation_account_bound",
                            {"account_id": ACCOUNT, "owner_user_id": OWNER, "environment": "paper"},
                            key="observation:account-binding")
        self.journal.set_kill_switch(True, "operator", request_id="initial-halt")

    def report(self, *, outcome="applied", needs_review=False, stamp=None, request_id="apply", **changes):
        halt = self.journal.latest("kill_switch_changed", "control")
        return self.journal.append("control", REPORT_EVENT, {
            "halt_id": halt["event_id"], "account_id": ACCOUNT, "owner_id": OWNER,
            "report": {"version": 2, "mode": "paper", "outcome": outcome, "orders_placed": 0,
                       "remaining_review_required": needs_review, "realized_pnl_unknown": True, **changes},
        }, key=request_id, timestamp=stamp or (NOW - timedelta(minutes=2)).isoformat())

    def process(self, cloud, *, now=NOW, verified=True):
        publisher = Publisher(CLOUD, transport=cloud, clock=lambda: now)
        return publisher.process_crypto_exit_resumes(self.journal, lambda created: resume_refusal(
            self.config, self.journal, broker_verified=verified, halt_seen=False,
            created_at=created, now=now, exits_only=True))

    def test_authority_survives_restart_but_does_not_open_entry_latch(self):
        self.report()
        cloud = Cloud([EXIT])
        self.assertEqual(self.process(cloud), [(EXIT["id"], "crypto_exits_resumed")])
        self.assertEqual(cloud.calls[-1][1]["kind"], ["eq.resume_crypto_exits"])
        self.assertEqual(cloud.calls[-1][2]["status"], "acknowledged")
        self.journal = Journal(self.journal.path)
        self.assertTrue(crypto_exits_permitted(self.journal))
        self.assertTrue(self.journal.kill_switch()["enabled"])
        self.assertFalse(self.journal.kill_switch()["flatten_requested"])
        self.assertEqual(resume_refusal(self.config, self.journal, broker_verified=True, halt_seen=False,
                         created_at=NOW - timedelta(seconds=2), now=NOW), "superseded_by_crypto_exit_resume")
        self.journal.set_kill_switch(False, "fresh full resume", request_id="full-resume")
        self.assertFalse(crypto_exits_permitted(self.journal))

    def test_preview_and_non_adopted_mismatch_do_not_grant_authority(self):
        self.report(outcome="preview")
        self.assertEqual(self.process(Cloud([EXIT]))[0][1], "crypto_reconciliation_review_required")
        self.report(needs_review=True, request_id="apply-mismatch")
        self.assertEqual(self.process(Cloud([EXIT]))[0][1], "crypto_reconciliation_review_required")
        self.assertFalse(crypto_exits_permitted(self.journal))

    def test_v3_excess_review_allows_only_protective_sells_of_journal_inventory(self):
        self.report(version=3, needs_review=True, protective_exits_review_required=False, remaining_order_count=0)
        self.assertEqual(self.process(Cloud([EXIT]))[0][1], "crypto_exits_resumed")
        self.assertTrue(crypto_exits_permitted(self.journal))
        self.assertTrue(self.journal.kill_switch()["enabled"])
        self.journal.append("crypto-paper", "crypto_paper_position",
                            {"pair": "ETH/USD", "qty": "0.125", "entry": "1700"}, key="test-owned")
        broker = RecordingTransport()

        def transport(method, url, headers, payload):
            if method == "GET" and urlsplit(url).path == "/v2/account":
                return {"id": ACCOUNT}
            return broker(method, url, headers, payload)

        client = CryptoPaperClient(self.config, transport=transport, clock=lambda: NOW)
        order = {**LIMIT, "qty": "0.5", "side": "sell", "symbol": "ETH/USD"}
        state = risk_state(kill_switch=True)
        with self.assertRaisesRegex(CryptoPaperError, "crypto_exit_journal_position_unverified"):
            client.submit_order({**order, "symbol": "SOL/USD"}, risk_state=state, journal=self.journal,
                                protective=True, context={"reason": "stop_hit"})
        for side, reason in (("buy", "stop_hit"), ("sell", "ai_exit")):
            with self.subTest(side=side), self.assertRaises(CryptoPaperError):
                client.submit_order({**order, "side": side}, risk_state=state, journal=self.journal,
                                    protective=True, context={"reason": reason})
        self.assertEqual(broker.calls, [])
        client.submit_order(order, risk_state=state, journal=self.journal,
                            protective=True, context={"reason": "stop_hit"})
        self.assertEqual([(row["method"], row["payload"]["symbol"], row["payload"]["qty"])
                          for row in broker.calls], [("POST", "ETH/USD", "0.125")])

    def test_v3_missing_outstanding_or_unsafe_evidence_keeps_exits_halted(self):
        incomplete = ({}, {"protective_exits_review_required": False},
                      {"protective_exits_review_required": True, "remaining_order_count": 0},
                      {"protective_exits_review_required": False, "remaining_order_count": 1},
                      {"protective_exits_review_required": False, "remaining_order_count": False})
        for index, changes in enumerate(incomplete):
            with self.subTest(changes=changes):
                self.report(version=3, request_id=f"apply-{index}", **changes)
                self.assertEqual(self.process(Cloud([EXIT]))[0][1], "crypto_reconciliation_review_required")
                self.assertFalse(crypto_exits_permitted(self.journal))

    def test_timezone_naive_receipt_is_refused(self):
        self.report(stamp="2026-10-16T13:28:00")
        self.assertEqual(self.process(Cloud([EXIT]))[0][1], "resume_check_failed")
        self.assertFalse(crypto_exits_permitted(self.journal))

    def test_emergency_and_unverified_account_cannot_authorize(self):
        self.report()
        self.assertEqual(self.process(Cloud([EXIT]), verified=False)[0][1], "broker_paper_check_failed")
        self.journal.set_kill_switch(True, "emergency", flatten=True, request_id="emergency")
        self.assertEqual(self.process(Cloud([EXIT]))[0][1], "emergency_flatten_requires_review")
        self.assertFalse(crypto_exits_permitted(self.journal))

    def test_failed_ack_is_idempotent_and_a_later_halt_wins(self):
        self.report()
        cloud = Cloud([EXIT], fail_patch=True)
        self.assertEqual(self.process(cloud)[0][1], "crypto_exits_resumed")
        self.assertTrue(crypto_exits_permitted(self.journal))
        cloud.fail_patch = False
        self.assertEqual(self.process(cloud)[0][1], "crypto_exits_resumed")
        self.assertEqual(len(self.journal.events(event_type=CRYPTO_EXIT_EVENT)), 1)
        self.journal.set_kill_switch(True, "new pause", request_id="later-halt")
        self.assertFalse(crypto_exits_permitted(self.journal))
        self.assertEqual(self.process(cloud)[0][1], "resume_check_failed")
        self.assertEqual(len(self.journal.events(event_type=CRYPTO_EXIT_EVENT)), 1)

    def test_newer_recovery_invalidates_an_exit_only_grant(self):
        self.report()
        self.process(Cloud([EXIT]))
        self.report(outcome="preview", request_id="later-preview", stamp=(NOW + timedelta(seconds=1)).isoformat())
        self.assertFalse(crypto_exits_permitted(self.journal))


class LegacyRecoverySchemaTests(unittest.TestCase):
    def simulate(self, *, old_rows, message="column paper_commands.request_payload does not exist",
                 code="42703", status=400):
        calls = []

        def transport(method, url, headers, payload):
            self.assertEqual(method, "GET")
            query = parse_qs(urlsplit(url).query)
            self.assertEqual(query["owner_id"], ["eq." + OWNER])
            self.assertEqual(query["kind"], ["eq.reconcile_crypto_orphans"])
            self.assertEqual(query["status"], ["eq.queued"])
            calls.append(query)
            if "request_payload" in query["select"][0]:
                error_body = json.dumps({"message": message, "code": code, "details": "secret-text"}).encode()
                raise HTTPError(url, status, "invented", {}, BytesIO(error_body))
            if isinstance(old_rows, Exception):
                raise old_rows
            return old_rows

        publisher = Publisher(CLOUD, transport=transport, clock=lambda: NOW)
        outcomes = process_commands(publisher, None, None, CLOUD,
                                    account_id=ACCOUNT, clock=lambda: NOW, before_publish=None)
        return outcomes, calls

    def test_empty_legacy_projection_allows_resume_with_explicit_schema_blocker(self):
        outcomes, calls = self.simulate(old_rows=[])
        self.assertEqual(outcomes, [{"outcome": SCHEMA_MISSING, "legacy_queue_empty": True}])
        self.assertEqual(len(calls), 2)
        self.assertFalse(recovery_blocks_orders(outcomes))
        self.assertNotIn("secret-text", repr(outcomes))

    def test_known_postgrest_missing_result_column_is_detected(self):
        outcomes, calls = self.simulate(old_rows=[], code="PGRST204", message=(
            "Could not find the 'result' column of 'paper_commands' in the schema cache"))
        self.assertEqual(len(calls), 2)
        self.assertEqual(outcomes, [{"outcome": SCHEMA_MISSING, "legacy_queue_empty": True}])

    def test_unproved_or_nonempty_legacy_projection_fails_closed(self):
        for old_rows in ([{"id": EXIT["id"]}], {"rows": []}, TimeoutError("test")):
            with self.subTest(old_rows=old_rows):
                outcomes, calls = self.simulate(old_rows=old_rows)
                self.assertEqual(outcomes, [{"outcome": SCHEMA_MISSING, "legacy_queue_empty": False}])
                self.assertEqual(len(calls), 2)
                self.assertTrue(recovery_blocks_orders(outcomes))

    def test_unrelated_missing_column_and_server_failure_do_not_fallback(self):
        for options in ({"message": "column paper_commands.owner_id does not exist"}, {"status": 503},
                        {"code": "PGRST100"}):
            with self.subTest(options=options):
                outcomes, calls = self.simulate(old_rows=[], **options)
                self.assertEqual(outcomes, [{"outcome": "reconcile_channel_unavailable"}])
                self.assertEqual(len(calls), 1)
                self.assertTrue(recovery_blocks_orders(outcomes))

    def test_observer_reports_old_schema_and_resumes_only_with_proved_empty_queue(self):
        for legacy_rows in ([], [{"id": EXIT["id"]}]):
            with self.subTest(legacy_rows=legacy_rows), tempfile.TemporaryDirectory() as directory:
                fixture = Fixture(directory, armed=True)
                config = replace(fixture.config, owner_user_id=OWNER, supabase_url=CLOUD.supabase_url,
                                 supabase_service_role_key=CLOUD.supabase_service_role_key)
                journal = Journal(config.db_path)
                journal.set_kill_switch(True, "owner halt", request_id="legacy-test-halt")
                command = {**RESUME, "created_at": (fixture.venue.now - timedelta(seconds=5)).isoformat()}

                def transport(method, url, headers, payload):
                    target = urlsplit(url)
                    if method == "POST" and target.path.endswith("worker_state"):
                        return [payload]
                    self.assertTrue(target.path.endswith("paper_commands"))
                    params = parse_qs(target.query)
                    if params["kind"] == ["eq.reconcile_crypto_orphans"]:
                        if "request_payload" in params["select"][0]:
                            missing = b'{"code":"42703","message":"column paper_commands.request_payload does not exist"}'
                            raise HTTPError(url, 400, "invented", {}, BytesIO(missing))
                        return legacy_rows
                    if params["kind"] == ["eq.resume_entries"]:
                        if method == "PATCH":
                            command.update(payload)
                        return [command]
                    return []

                publisher = Publisher(config, transport=transport, clock=lambda: fixture.venue.now)
                with offline_observation_worker(config, provider=fixture.client, snapshot_builder=fixture,
                                                publisher=publisher, clock=lambda: fixture.venue.now) as worker:
                    result = worker.cycle()
                    health = Application(config, paper_worker=worker).health()
                self.assertEqual(health["crypto_reconciliation_status"], SCHEMA_MISSING)
                self.assertIn(SCHEMA_MISSING, result["blockers"])
                self.assertFalse(health["crypto_exits_only"])
                self.assertEqual(health["kill_switch"]["enabled"], bool(legacy_rows))
                self.assertEqual(command["status"], "queued" if legacy_rows else "acknowledged")
                self.assertTrue(all(row["method"] == "GET" for row in fixture.venue.calls))
