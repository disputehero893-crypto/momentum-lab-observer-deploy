"""Autopilot guard edges on the local fake venue. No network, keys or real orders.

Every runner uses the in-memory ``FakeVenue`` transport from ``worker_fakes``,
a pinned venue clock and synthetic UUIDs. The scheduler wait is replaced so
no test sleeps.
"""
from dataclasses import replace
import tempfile
import unittest
from types import SimpleNamespace

from momentum.alpaca import PaperClient
from momentum.autopilot import AutopilotError, PaperAutopilot, identifier
from worker_fakes import armed_config, FakeVenue

OWNER = "11111111-1111-4111-8111-111111111111"
ACCOUNT = "22222222-2222-4222-8222-222222222222"


class AutopilotGuardEdgeTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.cfg = replace(armed_config(self.directory.name), owner_user_id=OWNER)
        self.venue = FakeVenue(self.cfg)
        self.environment = "paper"

        def transport(method, url, headers, payload):
            result = self.venue.request(method, url, headers, payload)
            if url.endswith("/v2/account"):
                result["id"] = ACCOUNT
            return result
        self.client = PaperClient(self.cfg, transport=transport, clock=lambda: self.venue.now)
        self.builder = SimpleNamespace(build_watchlist=lambda: [self.venue.snapshot(bid="9.81", ask="9.82")])
        self.accounting = SimpleNamespace(collect=lambda account_id:
            {**self.venue.ledger(), "complete": True, "account_id": account_id,
             "environment": self.environment})

    def runner(self, cfg=None, account=ACCOUNT, **kwargs):
        return PaperAutopilot(cfg or self.cfg, account_id=account, provider=self.client,
            builder=self.builder, accounting=self.accounting, clock=lambda: self.venue.now, **kwargs)

    def posts(self):
        return [c for c in self.venue.calls if c["method"] in {"POST", "PATCH", "DELETE"}]

    def command(self, runner, **changes):
        values = dict(owner_id=OWNER, action="pause", request_id="pause-1",
                      configuration_version=runner.config_version, consent=False)
        values.update(changes)
        return runner.command(**values)

    # ---- identifier ------------------------------------------------------------------------
    def test_identifier_accepts_bounded_slugs_and_rejects_everything_else(self):
        self.assertEqual(identifier("a"), "a")
        longest = "A" + "b_-9" * 19 + "abc"
        self.assertEqual(len(longest), 80)
        self.assertEqual(identifier(longest), longest)
        for bad in ("", "-leading", "_leading", "has space", "a" * 81, "semi;colon", None, 7, b"abc"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(AutopilotError, "invalid_request_id"):
                    identifier(bad)

    # ---- construction ----------------------------------------------------------------------
    def test_construction_requires_paper_mode_and_an_owner(self):
        for cfg in (replace(self.cfg, owner_user_id=""), replace(self.cfg, owner_user_id=None),
                    replace(self.cfg, mode="demo")):
            with self.subTest(mode=cfg.mode, owner=cfg.owner_user_id):
                with self.assertRaisesRegex(AutopilotError, "paper_owner_configuration_required"):
                    self.runner(cfg)

    def test_construction_requires_canonical_uuid_owner_and_account(self):
        for account, owner in (
                (ACCOUNT.replace("-", ""), OWNER),            # parses, not canonical
                ("{%s}" % ACCOUNT, OWNER),                    # parses, not canonical
                ("AAAAAAAA-2222-4222-8222-222222222222", OWNER),  # upper case, not canonical
                ("not-a-uuid", OWNER),
                (None, OWNER),                                # TypeError path
                (12345, OWNER),                               # AttributeError/TypeError path
                (ACCOUNT, OWNER.replace("-", "")),
                (ACCOUNT, "urn:uuid:" + OWNER),
                (ACCOUNT, "owner"),
        ):
            with self.subTest(account=account, owner=owner):
                with self.assertRaisesRegex(AutopilotError, "invalid_owner_or_account"):
                    self.runner(replace(self.cfg, owner_user_id=owner), account=account)
        self.assertEqual(self.venue.calls, [])

    def test_customer_binding_dependencies_are_type_checked(self):
        with self.assertRaisesRegex(AutopilotError, "customer_binding_and_loader_required_together"):
            self.runner(customer_binding=object())
        with self.assertRaisesRegex(AutopilotError, "customer_binding_and_loader_required_together"):
            self.runner(settings_loader=lambda owner: {})
        with self.assertRaisesRegex(AutopilotError, "invalid_customer_settings_dependencies"):
            self.runner(customer_binding=object(), settings_loader=lambda owner: {})
        self.assertEqual(self.venue.calls, [])

    # ---- lifecycle -------------------------------------------------------------------------
    def test_runner_cannot_be_reentered_while_active_or_after_exit(self):
        runner = self.runner()
        with runner:
            with self.assertRaisesRegex(AutopilotError, "runner_cannot_be_reentered"):
                runner.__enter__()
            self.assertTrue(runner.active)
        with self.assertRaisesRegex(AutopilotError, "runner_cannot_be_reentered"):
            runner.__enter__()
        self.assertFalse(runner.active)
        self.assertEqual(self.posts(), [])

    def test_observer_binding_for_another_account_blocks_startup_and_releases_session(self):
        runner = self.runner()
        runner.journal.append("observation", "account_binding",
            {"owner_user_id": OWNER, "account_id": "33333333-3333-4333-8333-333333333333",
             "environment": "paper"}, key="observation:account-binding")
        with self.assertRaisesRegex(AutopilotError, "observer_account_binding_mismatch"):
            runner.__enter__()
        self.assertFalse(runner.active)
        self.assertIsNone(runner.journal.event_by_key("autopilot:binding"))
        # The session lease was released: a fresh runner with a matching binding starts.
        self.directory2 = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory2.cleanup)
        cfg = replace(self.cfg, db_path=self.directory2.name + "/journal.sqlite3")
        fresh = self.runner(cfg)
        fresh.journal.append("observation", "account_binding",
            {"owner_user_id": OWNER, "account_id": ACCOUNT, "environment": "paper"},
            key="observation:account-binding")
        with fresh:
            self.assertTrue(fresh.active)
        self.assertEqual(self.posts(), [])

    # ---- commands --------------------------------------------------------------------------
    def test_command_validation_happens_before_anything_is_journaled(self):
        with self.runner() as runner:
            runner.cycle()
            cases = (
                ({"action": "buy"}, "unsupported_command"),
                ({"action": "ACTIVATE"}, "unsupported_command"),
                ({"request_id": "bad id"}, "invalid_request_id"),
                ({"consent": 1}, "invalid_consent"),
                ({"configuration_version": ""}, "invalid_configuration_version"),
                ({"configuration_version": "v" * 129}, "invalid_configuration_version"),
                ({"configuration_version": 5}, "invalid_configuration_version"),
                ({"configuration_version": None}, "invalid_configuration_version"),
            )
            for changes, code in cases:
                with self.subTest(changes=changes):
                    with self.assertRaisesRegex(AutopilotError, code):
                        self.command(runner, **changes)
            self.assertEqual(runner.journal.events("autopilot", event_type="autopilot_command"), [])
            # A 128-char version is in bounds (pause does not need the exact version).
            self.assertFalse(self.command(runner, configuration_version="v" * 128)["duplicate"])
        self.assertEqual(self.posts(), [])

    def test_commands_and_cycles_refused_when_not_running(self):
        runner = self.runner()
        with self.assertRaisesRegex(AutopilotError, "worker_not_running"):
            self.command(runner)
        with self.assertRaisesRegex(AutopilotError, "worker_not_running"):
            runner.cycle()
        with runner:
            runner.cycle()
        for call in (lambda: self.command(runner), runner.cycle):
            with self.assertRaisesRegex(AutopilotError, "worker_not_running"):
                call()
        self.assertEqual(self.posts(), [])

    # ---- cycle -----------------------------------------------------------------------------
    def test_ledger_for_another_environment_blocks_the_cycle_without_detail(self):
        self.environment = "live"
        with self.runner() as runner:
            result = runner.cycle()
        self.assertEqual(result["state"], "blocked")
        self.assertFalse(result["reconciled"])
        self.assertFalse(result["entries_enabled"])
        self.assertIn("execution_cycle_failed", result["blockers"])
        self.assertNotIn("accounting_binding", str(result))
        self.assertEqual(self.posts(), [])

    def test_ledger_for_another_account_blocks_the_cycle(self):
        self.accounting.collect = lambda account_id: {**self.venue.ledger(), "complete": True,
            "account_id": "33333333-3333-4333-8333-333333333333", "environment": "paper"}
        with self.runner() as runner:
            result = runner.cycle()
        self.assertEqual(result["state"], "blocked")
        self.assertIn("execution_cycle_failed", result["blockers"])
        self.assertEqual(self.posts(), [])

    def test_unreconciled_session_without_errors_is_still_blocked(self):
        seen = []
        with self.runner() as runner:
            def session_cycle(**kwargs):
                seen.append(kwargs)
                return {"reconciled": False, "positions_confirmed_flat": False, "actions": []}
            runner.session.cycle = session_cycle
            result = runner.cycle()
        self.assertEqual(result["state"], "blocked")
        self.assertIn("execution_reconciliation_incomplete", result["blockers"])
        self.assertFalse(result["reconciled"])
        self.assertFalse(result["entries_enabled"])
        self.assertEqual(len(seen), 1)
        self.assertFalse(seen[0]["execute"])
        self.assertFalse(seen[0]["allow_entries"])
        self.assertEqual(self.posts(), [])

    # ---- scheduler -------------------------------------------------------------------------
    def test_scheduler_waits_between_cycles_but_not_after_the_last(self):
        waits = []
        with self.runner(replace(self.cfg, poll_seconds=7)) as runner:
            runner.stop_event.wait = lambda seconds: waits.append(seconds)
            self.assertEqual(runner.run(max_cycles=3), 3)
        self.assertEqual(len(waits), 2)
        self.assertTrue(all(1.0 <= w <= 7 for w in waits))
        self.assertEqual(self.posts(), [])

    def test_scheduler_wait_floor_is_one_second(self):
        waits = []
        with self.runner(replace(self.cfg, poll_seconds=1)) as runner:
            runner.stop_event.wait = lambda seconds: waits.append(seconds)
            runner.run(max_cycles=2)
        self.assertEqual(waits, [1.0])

    def test_scheduler_stops_when_the_stop_event_is_set_during_a_wait(self):
        with self.runner() as runner:
            def stop(seconds):
                runner.stop_event.set()
            runner.stop_event.wait = stop
            self.assertEqual(runner.run(max_cycles=5), 1)
            self.assertEqual(runner.run(), 0)

    def test_scheduler_rejects_bad_cycle_limits(self):
        with self.runner() as runner:
            for bad in (0, -1, 1.0, "2", False):
                with self.subTest(bad=bad):
                    with self.assertRaisesRegex(AutopilotError, "invalid_cycle_limit"):
                        runner.run(max_cycles=bad)
        self.assertEqual(self.posts(), [])


if __name__ == "__main__":
    unittest.main()
