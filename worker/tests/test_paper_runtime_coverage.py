"""paper_runtime gate/lease/cycle/scheduler branches. Tests only, offline.

Stubs only: a fake provider (account dict), an in-memory journal, a stub
PaperSession, and patched ledger checks. No Alpaca, no keys, no network, no
orders. Nothing here changes runtime behavior.
"""
from datetime import datetime, timezone
from types import SimpleNamespace
import threading
import unittest
from unittest.mock import patch

from momentum import paper_runtime as pr
from momentum.config import PAPER_API_HOST
from momentum.paper_runtime import (
    PaperRuntimeError, PaperTradingWorker, evaluate_paper_gates, kill_latched,
    paper_account_confirmed, production_session_ledger)

ACCOUNT_ID = "11111111-1111-4111-8111-111111111111"
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=timezone.utc)
LIVE = "https://api.alpaca.markets"


def account(**extra):
    row = {"id": ACCOUNT_ID, "equity": "10000", "buying_power": "20000", "status": "ACTIVE",
           "trading_blocked": False, "account_blocked": False, "paper": True}
    row.update(extra)
    return row


def config(**extra):
    values = {"mode": "paper", "paper_enabled": True, "poll_seconds": 30, "blockers": ()}
    values.update(extra)
    cfg = SimpleNamespace(**values)
    cfg.paper_blockers = lambda: list(cfg.blockers)
    return cfg


class Provider:
    def __init__(self, acct=None, error=None):
        self.acct = account() if acct is None else acct
        self.error = error
        self.reads = 0

    def account(self):
        self.reads += 1
        if self.error is not None:
            raise self.error
        return self.acct


class MemJournal:
    def __init__(self, switch=None, *, switch_error=None, append_error=None, events_error=None):
        self.switch = {"enabled": False, "flatten_requested": False} if switch is None else switch
        self.switch_error = switch_error
        self.append_error = append_error
        self.events_error = events_error
        self.rows = []

    def kill_switch(self):
        if self.switch_error is not None:
            raise self.switch_error
        return self.switch

    def append(self, run_id, event_type, payload, *, key, timestamp=None):
        if self.append_error is not None and (self.append_error[0] in (None, event_type)):
            raise self.append_error[1]
        self.rows.append({"run_id": run_id, "event_type": event_type, "payload": payload,
                          "key": key, "timestamp": timestamp})

    def events(self, event_type=None):
        if self.events_error is not None:
            raise self.events_error
        return [row for row in self.rows if event_type is None or row["event_type"] == event_type]


class StubSession:
    """Stands in for PaperSession: records calls, returns a scripted result."""

    def __init__(self, config, provider, *, journal, snapshot_builder, clock, execution_guard):
        self.guard = execution_guard
        self.entered = 0
        self.exited = []
        self.calls = []
        self.result = None
        self.error = None

    def __enter__(self):
        self.entered += 1
        return self

    def __exit__(self, *args):
        self.exited.append(args)

    def cycle(self, *, snapshots, session_ledger, execute):
        self.calls.append({"snapshots": snapshots, "session_ledger": session_ledger, "execute": execute})
        if self.error is not None:
            raise self.error
        if self.result is not None:
            return self.result
        return {"actions": [], "errors": [], "execute_requested": execute}


class KillSwitchTests(unittest.TestCase):
    def test_latch_reads(self):
        self.assertFalse(kill_latched(MemJournal()))
        self.assertTrue(kill_latched(MemJournal({"enabled": True})))
        self.assertTrue(kill_latched(MemJournal({"enabled": False, "flatten_requested": True})))

    def test_unreadable_or_malformed_latch_fails_closed(self):
        self.assertTrue(kill_latched(MemJournal(switch_error=OSError("disk"))))
        self.assertTrue(kill_latched(MemJournal(switch_error=ValueError("bad row"))))
        for switch in (None, [], "off", 0):
            with self.subTest(switch=switch):
                journal = MemJournal()
                journal.switch = switch
                self.assertTrue(kill_latched(journal))


class AccountConfirmationTests(unittest.TestCase):
    def test_active_paper_account(self):
        self.assertTrue(paper_account_confirmed(account()))
        self.assertTrue(paper_account_confirmed(account(environment="PAPER", account_type="paper_trading")))
        self.assertTrue(paper_account_confirmed(account(environment=None)))
        no_flag = account()
        del no_flag["paper"]
        self.assertTrue(paper_account_confirmed(no_flag))

    def test_refused_accounts(self):
        cases = {
            "not a dict": None,
            "list": [account()],
            "bad id": account(id="not-a-uuid"),
            "negative equity": account(equity="-1"),
            "inactive": account(status="ACCOUNT_CLOSED"),
            "blocked": account(trading_blocked=True),
            "paper false": account(paper=False),
            "live environment": account(environment="live"),
            "live account_type": account(account_type="LIVE"),
            "other environment": account(environment="sandbox"),
        }
        for name, row in cases.items():
            with self.subTest(name):
                self.assertFalse(paper_account_confirmed(row))


class ProductionLedgerTests(unittest.TestCase):
    def test_unconfirmed_account_does_not_collect(self):
        with patch("momentum.autopilot.ExecutionAccounting") as accounting:
            got = production_session_ledger(config(), Provider(account(paper=False)), lambda: NOW)
        self.assertEqual(got, {"complete": False, "blockers": ["paper_account_check_failed"]})
        accounting.assert_not_called()

    def test_collect_adds_paper_environment_without_mutating_source(self):
        source = {"complete": True, "source": "activities"}
        provider = Provider()
        with patch("momentum.autopilot.ExecutionAccounting") as accounting:
            accounting.return_value.collect.return_value = source
            got = production_session_ledger("cfg", provider, "clk")
        accounting.assert_called_once_with("cfg", provider, "clk")
        accounting.return_value.collect.assert_called_once_with(ACCOUNT_ID)
        self.assertEqual(got, {"complete": True, "source": "activities", "environment": "paper"})
        self.assertNotIn("environment", source)

    def test_existing_environment_and_non_dict_ledgers_pass_through(self):
        for ledger in ({"complete": True, "environment": "live"}, None, ["x"]):
            with self.subTest(ledger=ledger):
                with patch("momentum.autopilot.ExecutionAccounting") as accounting:
                    accounting.return_value.collect.return_value = ledger
                    got = production_session_ledger(config(), Provider(), lambda: NOW)
                self.assertIs(got, ledger)

    def test_provider_or_accounting_errors_fail_closed(self):
        unavailable = {"complete": False, "blockers": ["session_ledger_unavailable"]}
        self.assertEqual(production_session_ledger(config(), Provider(error=OSError("net")), lambda: NOW), unavailable)
        with patch("momentum.autopilot.ExecutionAccounting") as accounting:
            accounting.return_value.collect.side_effect = RuntimeError("import failed")
            self.assertEqual(production_session_ledger(config(), Provider(), lambda: NOW), unavailable)


class GateTests(unittest.TestCase):
    def gates(self, cfg=None, provider=None, journal=None, url=PAPER_API_HOST, error=None):
        provider = provider or Provider()
        result = evaluate_paper_gates(cfg or config(), provider, journal or MemJournal(),
                                      broker_url=url, broker_url_error=error)
        return result, provider.reads

    def test_open(self):
        self.assertEqual(self.gates(), (("paper_gates_open", True), 1))

    def test_order_of_refusals(self):
        self.assertEqual(self.gates(config(mode="observe")), (("mode_not_paper", False), 0))
        self.assertEqual(self.gates(config(paper_enabled=False)), (("paper_trading_not_enabled", False), 0))
        self.assertEqual(self.gates(error="live_broker_url_refused"), (("live_broker_url_refused", False), 0))
        self.assertEqual(self.gates(url=LIVE), (("live_broker_url_refused", False), 0))
        self.assertEqual(self.gates(url="https://broker.example"), (("broker_url_not_paper_endpoint", False), 0))

    def test_local_blockers_before_account_read(self):
        cfg = config(blockers=("exact_paper_configuration_not_reviewed", "kill_switch_env", "other"))
        self.assertEqual(self.gates(cfg), (("kill_switch_env", False), 0))

    def test_account_failures(self):
        self.assertEqual(self.gates(provider=Provider(error=OSError("net"))), (("paper_account_check_failed", False), 1))
        self.assertEqual(self.gates(provider=Provider(account(environment="live"))),
                         (("paper_account_check_failed", False), 1))

    def test_kill_latch_then_review_hash(self):
        self.assertEqual(self.gates(journal=MemJournal({"enabled": True})), (("kill_switch_latched", False), 1))
        self.assertEqual(self.gates(journal=MemJournal(switch_error=OSError())), (("kill_switch_latched", False), 1))
        cfg = config(blockers=("exact_paper_configuration_not_reviewed",))
        self.assertEqual(self.gates(cfg), (("exact_paper_configuration_not_reviewed", False), 1))
        # The kill latch wins over a missing review.
        self.assertEqual(self.gates(cfg, journal=MemJournal({"enabled": True})), (("kill_switch_latched", False), 1))


class WorkerHarness(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(pr, "PaperSession", StubSession)
        patcher.start()
        self.addCleanup(patcher.stop)

    def worker(self, cfg=None, provider=None, journal=None, **kwargs):
        journal = journal if journal is not None else MemJournal()
        worker = PaperTradingWorker(cfg or config(), provider=provider or Provider(), journal=journal,
                                    snapshot_builder=object(), clock=lambda: NOW, **kwargs)
        return worker, journal


class LeaseTests(WorkerHarness):
    def test_instance_id_is_normalized_and_url_locked(self):
        worker, journal = self.worker(instance_id="AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA")
        self.assertEqual(worker.instance_id, "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
        with worker:
            start = journal.rows[0]
            self.assertEqual(start["event_type"], "paper_runtime_started")
            self.assertEqual(start["key"], "paper-runtime-start:" + worker.instance_id)
            self.assertTrue(start["payload"]["broker_url_locked"])
            self.assertFalse(start["payload"]["live_execution_supported"])
            self.assertEqual(start["timestamp"], NOW.isoformat())
        self.assertEqual(journal.rows[-1]["event_type"], "paper_runtime_stopped")
        self.assertEqual(worker.session.entered, 1)
        self.assertEqual(len(worker.session.exited), 1)

    def test_refused_broker_url_is_recorded_not_raised(self):
        worker, journal = self.worker(broker_url=LIVE)
        self.assertIsNone(worker.broker_url)
        self.assertEqual(worker.broker_url_error, "live_broker_url_refused")
        with worker:
            self.assertFalse(journal.rows[0]["payload"]["broker_url_locked"])

    def test_cannot_reenter_while_active_or_after_stop(self):
        worker, _journal = self.worker()
        with worker:
            with self.assertRaises(PaperRuntimeError) as caught:
                worker.__enter__()
            self.assertEqual(str(caught.exception), "paper_runtime_cannot_be_reentered")
        with self.assertRaises(PaperRuntimeError):
            worker.__enter__()
        self.assertEqual(worker.session.entered, 1)

    def test_start_journal_failure_releases_session_and_raises(self):
        journal = MemJournal(append_error=("paper_runtime_started", OSError("disk full")))
        worker, _ = self.worker(journal=journal)
        with self.assertRaises(OSError):
            worker.__enter__()
        self.assertFalse(worker._active)
        self.assertEqual(worker.session.entered, 1)
        self.assertEqual(worker.session.exited, [()])

    def test_stop_journal_failure_is_swallowed_and_reason_updated(self):
        journal = MemJournal()
        worker, _ = self.worker(journal=journal)
        worker.__enter__()
        worker.execution_reason = "paper_gates_open"
        worker.paper_execution_active = True
        journal.append_error = ("paper_runtime_stopped", OSError("disk full"))
        worker.__exit__(None, None, None)
        self.assertFalse(worker._active)
        self.assertFalse(worker.paper_execution_active)
        self.assertEqual(worker.execution_reason, "paper_runtime_stopped")
        self.assertTrue(worker.stop_event.is_set())
        self.assertEqual(worker.session.exited, [(None, None, None)])

    def test_stop_keeps_a_non_open_reason(self):
        worker, _ = self.worker()
        with worker:
            worker.execution_reason = "kill_switch_latched"
        self.assertEqual(worker.execution_reason, "kill_switch_latched")

    def test_acknowledged_orders_falls_back_to_last_count(self):
        journal = MemJournal()
        worker, _ = self.worker(journal=journal)
        journal.rows.append({"event_type": "paper_order_acknowledged"})
        self.assertEqual(worker._acknowledged_orders(), 1)
        worker.orders_submitted = 7
        journal.events_error = OSError("locked")
        self.assertEqual(worker._acknowledged_orders(), 7)
        self.assertEqual(worker.execution_status()["orders_submitted"], 7)

    def test_wrappers(self):
        worker, journal = self.worker()
        self.assertFalse(worker._kill_latched())
        journal.switch = {"enabled": True}
        self.assertTrue(worker._kill_latched())
        with patch.object(pr, "production_session_ledger", return_value={"x": 1}) as ledger:
            self.assertEqual(worker._production_ledger(), {"x": 1})
        ledger.assert_called_once_with(worker.config, worker.provider, worker.clock)
        with patch.object(pr, "paper_session_ledger_valid", return_value=True) as valid:
            self.assertTrue(worker._ledger_ready({"y": 2}))
        valid.assert_called_once_with({"y": 2}, NOW)

    def test_execution_status_is_never_live(self):
        worker, _ = self.worker()
        status = worker.execution_status()
        self.assertEqual(status, {"paper_trading_enabled": True, "paper_execution_active": False,
                                  "execution_reason": "awaiting_first_cycle", "live_execution_supported": False,
                                  "live_execution_locked": True, "orders_submitted": 0})
        with worker:
            worker.paper_execution_active = True
            self.assertTrue(worker.execution_status()["paper_execution_active"])
            worker.stop_event.set()
            self.assertFalse(worker.execution_status()["paper_execution_active"])

    def test_session_guard_follows_stop_event(self):
        worker, _ = self.worker()
        self.assertTrue(worker.session.guard())
        worker.stop_event.set()
        self.assertFalse(worker.session.guard())


class CycleTests(WorkerHarness):
    VALID = {"complete": True, "source": "test"}

    def cycle(self, worker, **kwargs):
        with patch.object(pr, "paper_session_ledger_valid", side_effect=lambda ledger, now: ledger == self.VALID):
            return worker.cycle(**kwargs)

    def test_requires_active_lease(self):
        worker, _ = self.worker()
        with self.assertRaises(PaperRuntimeError) as caught:
            worker.cycle()
        self.assertEqual(str(caught.exception), "paper_cycle_requires_active_lease")
        with worker:
            worker.stop_event.set()
            with self.assertRaises(PaperRuntimeError):
                worker.cycle()

    def test_concurrent_cycle_is_refused(self):
        worker, _ = self.worker()
        with worker:
            worker._cycle_lock.acquire()
            try:
                with self.assertRaises(PaperRuntimeError) as caught:
                    worker.cycle()
                self.assertEqual(str(caught.exception), "paper_cycle_already_running")
            finally:
                worker._cycle_lock.release()

    def test_open_gates_with_given_ledger_execute(self):
        worker, journal = self.worker()
        with worker:
            got = self.cycle(worker, snapshots=["s"], session_ledger=dict(self.VALID))
        self.assertEqual(got["execution_reason"], "paper_gates_open")
        self.assertTrue(got["execute_requested"])
        self.assertTrue(got["paper_execution_active"])
        self.assertEqual(worker.session.calls[0]["execute"], True)
        self.assertEqual(worker.session.calls[0]["snapshots"], ["s"])
        self.assertEqual([row["event_type"] for row in journal.rows].count("paper_execution_cycle"), 1)
        self.assertTrue(journal.rows[1]["key"].startswith("paper-cycle:"))
        self.assertIs(worker.latest["execution_reason"], got["execution_reason"])
        self.assertNotIn("session", worker.latest)

    def test_given_ledger_incomplete_downgrades_to_observe(self):
        worker, _ = self.worker()
        with worker:
            got = self.cycle(worker, session_ledger={"complete": False})
        self.assertEqual(got["execution_reason"], "session_ledger_incomplete")
        self.assertFalse(got["execute_requested"])
        self.assertFalse(got["paper_execution_active"])
        self.assertEqual(worker.session.calls[0]["execute"], False)

    def test_production_ledger_used_when_none_given(self):
        worker, _ = self.worker()
        with worker:
            with patch.object(pr, "production_session_ledger", return_value=dict(self.VALID)) as prod:
                got = self.cycle(worker)
            self.assertEqual(got["execution_reason"], "paper_gates_open")
            self.assertEqual(worker.session.calls[0]["session_ledger"], self.VALID)
            prod.assert_called_once()
            with patch.object(pr, "production_session_ledger",
                              return_value={"complete": False, "blockers": ["session_ledger_unavailable"]}):
                got = self.cycle(worker)
        self.assertEqual(got["execution_reason"], "session_ledger_incomplete")
        self.assertFalse(worker.session.calls[1]["execute"])

    def test_closed_gate_still_observes_with_empty_ledger(self):
        worker, _ = self.worker(journal=MemJournal({"enabled": True}))
        with worker:
            with patch.object(pr, "production_session_ledger") as prod:
                got = self.cycle(worker)
        prod.assert_not_called()
        self.assertEqual(got["execution_reason"], "kill_switch_latched")
        self.assertEqual(worker.session.calls, [{"snapshots": None, "session_ledger": {}, "execute": False}])

    def test_refused_url_or_disabled_flag_skips_the_session(self):
        for kwargs, cfg, reason in (({"broker_url": LIVE}, config(), "live_broker_url_refused"),
                                    ({}, config(paper_enabled=False), "paper_trading_not_enabled"),
                                    ({}, config(mode="observe"), "mode_not_paper")):
            with self.subTest(reason=reason):
                provider = Provider()
                worker, _ = self.worker(cfg, provider, **kwargs)
                with worker:
                    got = self.cycle(worker)
                self.assertEqual(got["execution_reason"], reason)
                self.assertEqual(worker.session.calls, [])
                self.assertIsNone(got["session"])
                self.assertEqual(provider.reads, 0)
                self.assertEqual(got["session_errors"], [])
                self.assertEqual(got["fills"], [])

    def test_session_exception_during_execute_currently_keeps_gates_open(self):
        # POSSIBLE BUG (pinned, not fixed): when PaperSession.cycle raises during an
        # executing cycle, the fallback dict copies execute_requested=bool(execute),
        # i.e. True, so the "execute_requested is not True" check never fires. The
        # cycle record and /health keep paper_execution_active=True with
        # execution_reason="paper_gates_open"; only session_errors shows
        # "paper_cycle_failed". The next cycle re-evaluates every gate.
        worker, _ = self.worker()
        with worker:
            worker.session.error = RuntimeError("boom")
            got = self.cycle(worker, session_ledger=dict(self.VALID))
            self.assertEqual(got["execution_reason"], "paper_gates_open")
            self.assertTrue(got["paper_execution_active"])
            self.assertTrue(got["execute_requested"])
            self.assertEqual(got["session_errors"], ["paper_cycle_failed"])
            self.assertEqual(got["session"], {"actions": [], "errors": ["paper_cycle_failed"],
                                              "execute_requested": True})
            self.assertTrue(worker.execution_status()["paper_execution_active"])

    def test_session_exception_while_observing_keeps_gate_reason(self):
        worker, _ = self.worker(journal=MemJournal({"enabled": True}))
        with worker:
            worker.session.error = RuntimeError("boom")
            got = self.cycle(worker)
        self.assertEqual(got["execution_reason"], "kill_switch_latched")
        self.assertEqual(got["session_errors"], ["paper_cycle_failed"])

    def test_session_that_did_not_confirm_execute_fails_the_cycle(self):
        worker, _ = self.worker()
        with worker:
            worker.session.result = {"actions": [], "errors": [], "execute_requested": False}
            got = self.cycle(worker, session_ledger=dict(self.VALID))
        self.assertEqual(got["execution_reason"], "paper_cycle_failed")
        self.assertFalse(got["paper_execution_active"])

    def test_fills_and_submitted_actions_from_session_actions(self):
        worker, journal = self.worker()
        with worker:
            worker.session.result = {
                "actions": [
                    {"submitted": True, "order": {"filled_qty": "5", "filled_avg_price": "9.81"}},
                    {"submitted": False, "order": {"filled_qty": "", "filled_avg_price": None}},
                    {"submitted": True},
                    {"order": "not-a-dict"},
                    "junk",
                ],
                "errors": ["quote_stale"],
                "execute_requested": True,
            }
            journal.rows.append({"event_type": "paper_order_acknowledged"})
            got = self.cycle(worker, session_ledger=dict(self.VALID))
        self.assertEqual(got["submitted_actions"], 2)
        self.assertEqual(len(got["fills"]), 2)
        self.assertEqual(got["fills"][1], {"filled_qty": None, "filled_avg_price": None})
        self.assertIsNotNone(got["fills"][0]["filled_qty"])
        self.assertEqual(got["session_errors"], ["quote_stale"])
        self.assertEqual(got["orders_submitted"], 1)
        self.assertFalse(got["live_execution_supported"])
        self.assertTrue(got["live_execution_locked"])
        self.assertEqual(got["runtime"], "serve_paper")

    def test_journal_write_failure_is_reported_not_raised(self):
        journal = MemJournal()
        worker, _ = self.worker(journal=journal)
        with worker:
            journal.append_error = ("paper_execution_cycle", OSError("disk full"))
            got = self.cycle(worker, session_ledger=dict(self.VALID))
            self.assertEqual(got["journal_error"], "paper_cycle_not_recorded")
            self.assertEqual(worker.latest["journal_error"], "paper_cycle_not_recorded")
            # The lock is released even after the failure: the next cycle runs.
            journal.append_error = None
            self.assertNotIn("journal_error", self.cycle(worker, session_ledger=dict(self.VALID)))


class SchedulerTests(WorkerHarness):
    def test_requires_lease_and_valid_max_cycles(self):
        worker, _ = self.worker()
        with self.assertRaises(PaperRuntimeError) as caught:
            worker.run(max_cycles=1)
        self.assertEqual(str(caught.exception), "paper_scheduler_requires_active_lease")
        with worker:
            for bad in (0, -1, 1.0, True, "2"):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        worker.run(max_cycles=bad)

    def test_bounded_run_waits_remaining_poll_time(self):
        worker, _ = self.worker(config(poll_seconds=30))
        waits = []
        ticks = iter([100.0, 104.0, 200.0, 229.5, 300.0])
        with worker:
            worker.cycle = lambda: {"ok": True}
            worker.stop_event.wait = lambda delay: waits.append(delay)
            self.assertEqual(worker.run(max_cycles=3, elapsed_clock=lambda: next(ticks)), 3)
        # 30 - 4 = 26; 30 - 29.5 = 0.5 floored to 1.0; no wait after the last cycle.
        self.assertEqual(waits, [26.0, 1.0])

    def test_bounded_run_reraises_cycle_errors(self):
        for error in (PaperRuntimeError("paper_cycle_already_running"), OSError("disk")):
            with self.subTest(error=error):
                worker, _ = self.worker()
                with worker:
                    def fail():
                        raise error
                    worker.cycle = fail
                    with self.assertRaises(type(error)):
                        worker.run(max_cycles=2, elapsed_clock=lambda: 0.0)
                    self.assertEqual(worker.execution_reason, "awaiting_first_cycle")

    def test_unbounded_run_survives_failures_until_stopped(self):
        worker, _ = self.worker(config(poll_seconds=0.2))
        calls = []
        waits = []

        def cycle():
            calls.append(1)
            if len(calls) == 1:
                raise OSError("transient")
            if len(calls) == 2:
                raise PaperRuntimeError("paper_cycle_already_running")
            if len(calls) >= 4:
                worker.stop_event.set()
            return {}

        with worker:
            worker.cycle = cycle
            worker.stop_event.wait = lambda delay: waits.append(delay)
            completed = worker.run(elapsed_clock=lambda: 0.0)
            self.assertEqual(worker.execution_reason, "paper_cycle_failed")
            self.assertFalse(worker.paper_execution_active)
        self.assertEqual(completed, 2)
        self.assertEqual(len(calls), 4)
        # Failure waits use max(1.0, poll_seconds); success waits are floored at 1.0 too.
        self.assertEqual(waits, [1.0, 1.0, 1.0, 1.0])

    def test_unbounded_run_does_not_catch_other_errors(self):
        worker, _ = self.worker()
        with worker:
            def fail():
                raise ValueError("bug")
            worker.cycle = fail
            with self.assertRaises(ValueError):
                worker.run(elapsed_clock=lambda: 0.0)

    def test_stop_from_another_thread_ends_the_loop(self):
        worker, _ = self.worker(config(poll_seconds=60))
        started = threading.Event()
        with worker:
            def cycle():
                started.set()
                return {}
            worker.cycle = cycle
            result = []
            thread = threading.Thread(target=lambda: result.append(worker.run()))
            thread.start()
            self.assertTrue(started.wait(5))
            worker.stop_event.set()
            thread.join(5)
            self.assertFalse(thread.is_alive())
        self.assertEqual(result, [1])


class AccountUnreachableBranchTests(unittest.TestCase):
    def test_non_dict_is_refused_by_identity_check_first(self):
        # paper_account_confirmed line 98-99 (isinstance check after _account_identity)
        # cannot fire: _account_identity already raises for non-dict input.
        with patch.object(pr, "_account_identity", return_value=ACCOUNT_ID):
            self.assertFalse(paper_account_confirmed(["not", "a", "dict"]))


if __name__ == "__main__":
    unittest.main()
