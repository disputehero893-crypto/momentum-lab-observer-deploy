"""Paper exploration changes, with invented quotes and an in-memory paper broker."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
import tempfile
import unittest

from momentum.ai_advisor import Signal
from momentum.ai_cotrade import build_ai_intent
from momentum.day_trade_core import DTBar, SessionClock
from momentum.day_trade_session import DayTradeEquitySession
from momentum.alpaca import PaperClient
from momentum.data import SnapshotBuilder
from momentum.journal import Journal
from momentum.ledger import paper_session_ledger_valid
from momentum.models import NY
from momentum.risk import RiskConfig
from momentum.ross_cameron_small_cap_v1 import ProviderSet, ScannerRow
from momentum.session import PaperSession
from momentum.small_cap_candle_patterns_iex_v1 import (
    CandleIexV1Params, SmallCapCandlePatternsIexV1, candidate_gate,
)
from momentum.strategy import StrategyConfig, evaluate_setup
from test_strategy import valid_snapshot
from worker_fakes import armed_config, FakeVenue
from test_day_trade_session import Broker as DayBroker, PROVIDERS, LEDGER, config as day_config


class Scanner:
    name = "invented scanner"

    def __init__(self, rows):
        self.rows = rows

    def scan(self, _):
        return list(self.rows)


def row(symbol="NEW", last="50"):
    return ScannerRow(symbol=symbol, last=Decimal(last), prior_close=Decimal("49"),
                      pct_change=Decimal("0.1"), rvol=Decimal("0.01"), rank=1)


class ExplorationSignalsTests(unittest.TestCase):
    def test_legacy_filters_do_not_veto_observed_movement(self):
        data = valid_snapshot()
        data.pop("facts")
        data.pop("rvol")
        data.pop("last_trade")
        data["quote"]["ask"] = "8.0"  # spread far beyond the legacy limit
        old = datetime.fromisoformat(data["now"]) - timedelta(seconds=45)
        data["quote"].update(timestamp=old.isoformat(), received_at=old.isoformat())
        result = evaluate_setup(data, StrategyConfig(paper_exploration_enabled=True))
        self.assertTrue(result.accepted, result.reasons)
        self.assertEqual(result.intent["mode"], "paper")
        self.assertEqual(result.reasons, ("paper_exploration_momentum",))

    def test_invalid_future_live_and_closed_inputs_still_cannot_signal(self):
        cfg = StrategyConfig(paper_exploration_enabled=True)
        for change in ("live", "future_quote", "future_bar", "closed", "no_history"):
            with self.subTest(change=change):
                data = valid_snapshot()
                if change == "live":
                    data["mode"] = "live"
                elif change == "future_quote":
                    data["quote"].update(timestamp="2026-10-16T14:00:00Z", received_at="2026-10-16T14:00:00Z")
                elif change == "future_bar":
                    data["bars"][-1]["available_at"] = "2026-10-16T14:00:00Z"
                elif change == "closed":
                    data["session"]["is_trading_day"] = False
                else:
                    data["bars"] = []
                self.assertFalse(evaluate_setup(data, cfg).accepted)

    def test_ai_entry_does_not_inherit_old_price_spread_or_five_bar_gates(self):
        data = valid_snapshot()
        data["feed"] = data["quote"]["feed"] = "iex"
        data["bars"] = data["bars"][-1:]
        data["bars"][0]["feed"] = "iex"
        data["quote"]["ask"] = "8"
        signal = Signal("DEMO", "ok", call="buy", pattern="breakout", price=4)
        intent, why = build_ai_intent(data, StrategyConfig(paper_exploration_enabled=True), signal, ())
        self.assertIsNotNone(intent, why)
        self.assertEqual(intent["mode"], "paper")
        data["mode"] = "live"
        self.assertIsNone(build_ai_intent(data, StrategyConfig(paper_exploration_enabled=True), signal, ())[0])

    def test_exploration_keeps_stock_entry_and_flatten_cutoffs(self):
        day = datetime(2026, 12, 4).date()
        normal = SessionClock.for_day(day)
        exploratory = SessionClock.for_day(day, paper_exploration_enabled=True)
        late = datetime(2026, 12, 4, 15, 55, tzinfo=NY)
        self.assertFalse(normal.entries_allowed(late))
        self.assertFalse(exploratory.entries_allowed(late.replace(minute=30)))
        self.assertTrue(exploratory.must_flatten(late.replace(minute=50)))
        self.assertFalse(exploratory.entries_allowed(late.replace(hour=16, minute=0)))
        early = SessionClock.for_day(day, time(13), paper_exploration_enabled=True)
        self.assertFalse(early.entries_allowed(late.replace(hour=12, minute=30)))
        self.assertTrue(early.must_flatten(late.replace(hour=12, minute=50)))

    def test_complete_ledger_requires_original_freshness_and_accounting_integrity(self):
        now = datetime(2026, 12, 4, 15, tzinfo=NY)
        ledger = {"complete": True, "source": "paper-broker-import", "environment": "paper",
                  "session_date": "2026-12-04", "as_of": (now - timedelta(seconds=90)).isoformat(),
                  "realized_pnl": "-500", "fees": "6"}
        self.assertFalse(paper_session_ledger_valid(ledger, now))
        ledger["as_of"] = now.isoformat()
        self.assertTrue(paper_session_ledger_valid(ledger, now))
        for edit in ({"complete": False}, {"environment": "live"}, {"fees": "NaN"},
                     {"session_date": "2026-12-03"}, {"as_of": (now + timedelta(seconds=1)).isoformat()}):
            self.assertFalse(paper_session_ledger_valid({**ledger, **edit}, now))

    def test_snapshot_builder_needs_today_only_and_isolates_missing_history(self):
        now = datetime(2026, 12, 4, 10, 0, 5, tzinfo=NY)

        class Prices:
            def __init__(self): self.calendar_requests = []
            def calendar(self, start, end):
                self.calendar_requests.append((start, end))
                return [{"date": "2026-12-04", "open": "09:30", "close": "16:00"}]
            def bars(self, symbol, start, end):
                self.assert_today = start.startswith("2026-12-04")
                if symbol == "DEMO-B":
                    raise ValueError("invented unavailable history")
                return [{"t": now.replace(minute=58 + n, hour=9, second=0).isoformat(),
                         "o": "10", "h": str(10.4 + n), "l": "9.9", "c": str(10.2 + n), "v": 8}
                        for n in range(2)]
            def snapshots(self, symbols):
                return {s: {"latestQuote": {"bp": "11.2", "ap": "11.3", "t": now.isoformat()}}
                        for s in symbols}

        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), paper_exploration_enabled=True,
                          metadata_path=directory + "/does-not-exist.json")
            client = Prices()
            builder = SnapshotBuilder(client, cfg, clock=lambda: now)
            builder.prepare()
            snapshots = {s["symbol"]: s for s in builder.build_watchlist()}
            self.assertEqual(client.calendar_requests, [("2026-12-04", "2026-12-04")])
            self.assertTrue(client.assert_today)
            self.assertTrue(evaluate_setup(snapshots["DEMO-A"], StrategyConfig(paper_exploration_enabled=True)).accepted)
            self.assertEqual(snapshots["DEMO-B"]["bars"], [])
            self.assertIn("intraday_bars_unavailable_or_invalid", snapshots["DEMO-B"]["observation_errors"])
            self.assertEqual(snapshots["DEMO-B"]["quote"]["ask"], "11.3")


class ExplorationCandleTests(unittest.TestCase):
    def engine(self):
        e = SmallCapCandlePatternsIexV1(
            RiskConfig(paper_exploration_enabled=True),
            ProviderSet(gainers_scanner=Scanner([row("ONE"), row("TWO")])) )
        e.start_session(datetime(2026, 12, 4).date())
        e.set_paper_account(equity="100000", buying_power="100000")
        e.refresh_candidates(datetime(2026, 12, 4, 10, tzinfo=NY))
        return e

    def test_missing_float_and_low_rvol_are_observations_not_vetoes(self):
        good, reasons, info = candidate_gate(row(), None, None,
                                            datetime(2026, 12, 4, 10, tzinfo=NY),
                                            CandleIexV1Params(paper_exploration_enabled=True))
        self.assertTrue(good, reasons)
        self.assertIn("float_unknown", info["legacy_filter_reasons"])
        self.assertTrue(self.engine().can_trade)

    def test_equity_slot_and_daily_loss_remain_hard_while_exploring(self):
        e = self.engine()
        e.counters.campaigns_total = 30
        e.counters.consecutive_losses = 8
        e.counters.halted_reason = "three_consecutive_losses"

        def evaluate(symbol, start):
            for index in range(2):
                price = Decimal("50") + index
                b = DTBar(symbol, start + timedelta(minutes=index), price, price + Decimal("0.5"),
                          price - Decimal("0.2"), price + Decimal("0.3"), 10,
                          received_at=start + timedelta(minutes=index + 1, seconds=1))
                decisions = e.on_bar(b)
            return decisions, b.end

        start = datetime(2026, 12, 4, 10, 1, tzinfo=NY)
        decisions, at = evaluate("ONE", start)
        accepted = next((d for d in decisions if d.accepted), None)
        self.assertIsNotNone(accepted, decisions)
        self.assertLessEqual(Decimal(accepted.intent["entry_limit"]) * accepted.intent["qty"], 1000)
        e.on_entry_filled("ONE", accepted.intent["qty"], accepted.intent["entry_limit"], at)
        second, _ = evaluate("TWO", start + timedelta(minutes=1))
        self.assertFalse(any(d.accepted for d in second), second)
        self.assertIn("one_position_at_a_time", {reason for d in second for reason in d.reasons})
        e.counters.realized_pnl = "-75"
        actions = e.manage(at, {})
        self.assertTrue(any(d.intent.get("side") == "sell" for d in actions if d.intent))
        self.assertEqual(e.counters.halted_reason, "daily_loss_limit")


class RecordingAdvisor:
    enabled = True
    mode = "cotrade"

    def __init__(self):
        self.call = "buy"
        self.fills = []
        self.ledgers = []
        self.intent_outcomes = []
        self.candidates = []

    def start_reads(self, _): pass
    def wait(self): pass
    def close(self): pass
    def signal(self, symbol): return Signal(symbol, "ok", call=self.call, pattern="breakout")
    def classify(self, accepted, signal): return "confluence" if accepted and signal.call == "buy" else "rules" if accepted else "ai" if signal.call == "buy" else None
    def wants_ai_entry(self, _): return None
    def note_candidate(self, *args, **kwargs): self.candidates.append((args, kwargs))
    def record_confirmed_fills(self, records): self.fills.extend(deepcopy(records))
    def record_accounting_snapshot(self, ledger): self.ledgers.append(deepcopy(ledger))
    def record_outcome(self, *args): self.intent_outcomes.append(args)


class ExplorationSessionTests(unittest.TestCase):
    def test_gemini_exit_submits_with_a_single_approved_equity_slot(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), paper_exploration_enabled=True)
            cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            venue, ai = FakeVenue(cfg), RecordingAdvisor()
            with PaperSession(cfg, venue.client, clock=lambda: venue.now, advisor=ai) as session:
                snapshots = lambda: [venue.snapshot("DEMO-A"), venue.snapshot("DEMO-B")]
                session.cycle(snapshots=snapshots(), session_ledger=venue.ledger(), execute=True)
                first = next(o for o in venue.orders.values() if o["symbol"] == "DEMO-A")
                self.assertEqual(len(venue.orders), 1)
                venue.fill(first["client_order_id"], int(first["qty"]), first["limit_price"])
                venue.advance()
                ai.call = "sell"
                result = session.cycle(snapshots=snapshots(), session_ledger=venue.ledger(), execute=True)
                self.assertTrue(any(a["kind"] == "paper_exit_intent" and a["submitted"]
                                    and a["intent"]["symbol"] == "DEMO-A" for a in result["actions"]), result)
                self.assertFalse(any(a["kind"] == "exit_waiting_for_opening_order_reconciliation"
                                     for a in result["actions"]), result)

    def test_exploration_reconciles_beyond_the_old_lifetime_request_cap(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), paper_exploration_enabled=True)
            cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            venue = FakeVenue(cfg)
            with PaperSession(cfg, venue.client, clock=lambda: venue.now, advisor=False) as session:
                for number in range(1001):
                    cid = f"mlab_invented_past_{number}"
                    payload = {"client_order_id": cid,
                               "intent": {"symbol": "DEMO-A", "side": "buy"}, "request": {"qty": "1"}}
                    session.journal.append("paper-history", "paper_order_requested", payload,
                                           key="paper-request:" + cid)
                    venue.orders[cid] = {"id": f"invented-{number}", "client_order_id": cid,
                                         "symbol": "DEMO-A", "side": "buy", "qty": "1", "filled_qty": "0",
                                         "filled_avg_price": None, "status": "canceled"}
                result = session._reconcile("paper-review", venue.now)
                self.assertTrue(result["reconciled"], result["errors"])
                self.assertEqual(len(result["orders"]), 1001)
                self.assertEqual(result["positions"], [])

    def test_single_entry_and_ai_exit_learn_only_broker_fills(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg = replace(armed_config(directory), paper_exploration_enabled=True,
                          paper_order_equity_fraction=0.2)
            cfg = replace(cfg, paper_reviewed_config_hash=cfg.review_hash())
            venue, ai = FakeVenue(cfg), RecordingAdvisor()
            with PaperSession(cfg, venue.client, clock=lambda: venue.now, advisor=ai) as session:
                initial = session.cycle(snapshots=[venue.snapshot("DEMO-A"), venue.snapshot("DEMO-B")],
                                        session_ledger=venue.ledger(), execute=True)
                buys = [a for a in initial["actions"] if a["kind"] == "paper_entry_intent" and a["submitted"]]
                self.assertEqual(len(buys), 1, initial)
                self.assertLessEqual(Decimal(buys[0]["intent"]["notional"]), 1000)
                self.assertLessEqual(Decimal(buys[0]["intent"]["planned_risk"]), 25)
                self.assertEqual(ai.fills, [])
                for cid, order in list(venue.orders.items()):
                    venue.fill(cid, int(order["qty"]), order["limit_price"])
                venue.advance()
                ai.call = "sell"
                result = session.cycle(snapshots=[venue.snapshot("DEMO-A"), venue.snapshot("DEMO-B")],
                                       session_ledger=venue.ledger(), execute=True)
                sells = [a for a in result["actions"] if a["kind"] == "paper_exit_intent" and a["submitted"]]
                self.assertEqual(len(sells), 1, result)
                self.assertEqual(ai.intent_outcomes, [])
                self.assertTrue(ai.fills)
                self.assertTrue(all(r["side"] == "buy" for r in ai.fills))
                self.assertTrue(all(Decimal(r["filled_qty"]) > 0 for r in ai.fills))
                self.assertTrue(all(r["intent"]["setup_id"] == r["setup_id"] for r in ai.fills))
                self.assertTrue(all(r["intent"]["ai_signal"]["call"] == "buy" for r in ai.fills))
                self.assertTrue(any(args[1]["side"] == "sell" and kwargs["submitted"]
                                    and kwargs["outcome"] == "exit_intent" for args, kwargs in ai.candidates))
                self.assertTrue(ai.ledgers)

    def test_smallcap_shared_advisor_can_buy_sell_and_record_actual_fills(self):
        class BudgetBroker(DayBroker):
            def request(self, method, url, headers, payload):
                result = super().request(method, url, headers, payload)
                if url.endswith("/v2/account"):
                    result.update(equity="20000", buying_power="20000")
                return result

        with tempfile.TemporaryDirectory() as directory:
            cfg = day_config(directory, paper_exploration_enabled=True,
                             paper_order_equity_fraction=0.2)
            broker, ai = BudgetBroker(), RecordingAdvisor()
            client = PaperClient(cfg, transport=broker.request, clock=lambda: broker.now)
            journal = Journal(cfg.db_path, sample_seconds=0, min_free_bytes=0)
            session = DayTradeEquitySession(cfg, client, journal, providers=PROVIDERS,
                                            clock=lambda: broker.now, advisor=ai)
            first = session.cycle(execute=True, session_ledger=LEDGER)
            self.assertEqual(first["orders_submitted"], 1, first)
            self.assertEqual(broker.posts[0]["side"], "buy")
            self.assertEqual(ai.fills, [])
            cid = next(iter(broker.orders))
            broker.fill(cid)
            broker.now += timedelta(seconds=1)
            ai.call = "sell"
            second = session.cycle(execute=True, session_ledger=LEDGER)
            self.assertTrue(any(a["kind"] == "day_trade_exit" and a["submitted"]
                                for a in second["actions"]), second)
            self.assertTrue(ai.fills)
            self.assertTrue(all(r["side"] == "buy" for r in ai.fills))
            self.assertTrue(all(r["intent"]["setup_id"] == r["setup_id"] for r in ai.fills))
            self.assertTrue(any(kwargs["submitted"] for _, kwargs in ai.candidates))
            self.assertTrue(any(args[1]["side"] == "sell" and kwargs["submitted"]
                                and kwargs["outcome"] == "exit_intent" for args, kwargs in ai.candidates))
            self.assertEqual(ai.intent_outcomes, [])


if __name__ == "__main__":
    unittest.main()
