"""Owner-scoped, read-only broker recovery for a halted paper journal."""
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
import re
from time import monotonic
from uuid import UUID

from .alpaca import BrokerError, assert_paper_broker_url
from .config import PAPER_API_HOST
from .crypto_execution import CLIENT_ID
from .crypto_inventory import REPORT_EVENT, SELL_REVIEW_STATUSES, recovered_inventory
from .crypto_orphan_evidence import verify_missing_requests
from .crypto_pnl import UNKNOWN_PNL_ACK_EVENT, replay_crypto_pnl, unattributed_realized_loss, unknown_pnl_acknowledgment
from .journal import canonical_json


RECONCILE_KIND = "reconcile_crypto_orphans"
COMMAND_COLUMNS = "id,owner_id,kind,nonce,status,created_at,acknowledged_at,error,request_payload,result"
LEGACY_COMMAND_COLUMNS = COMMAND_COLUMNS.removesuffix(",request_payload,result")
SCHEMA_MISSING = "crypto_reconciliation_schema_missing"
RUN_ID = "crypto-paper"
MAX_REQUESTS = 64
MAX_REPORT_AGE = 900
PAIR = re.compile(r"([A-Z0-9]{2,16})/?USD\Z")
BROKER_ASSET_CLASSES = {"crypto", "us_equity", "us_option", "event_contract", "ipo"}


class ReconcileRefused(ValueError):
    pass


def _uuid(value):
    result = str(UUID(value))
    if result != value:
        raise ValueError("noncanonical UUID")
    return result


def _time(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.utcoffset() is None:
        raise ValueError("timestamp requires timezone")
    return moment


def _pair(symbol):
    match = PAIR.fullmatch(symbol) if isinstance(symbol, str) else None
    if match is None:
        raise ReconcileRefused("unsupported_crypto_symbol")
    return match[1] + "/USD"


def _decimal(value, *, signed=False):
    try:
        text = str(value)
        number = Decimal(text)
        if (len(text) > 48 or not number.is_finite() or abs(number) > 10**18
                or number.as_tuple().exponent < -18 or (number < 0 and not signed)):
            raise ValueError
        return number
    except (ArithmeticError, ValueError, TypeError):
        raise ReconcileRefused("invalid_position_quantity") from None


def _client_id(value):
    if not isinstance(value, str) or not CLIENT_ID.fullmatch(value):
        raise ReconcileRefused("invalid_request_client_order_id")
    return value


def _intent(raw):
    if raw == {} or raw == {"dry_run": True}:
        return True, None, frozenset(), frozenset(), frozenset(), None
    if (not isinstance(raw, dict) or set(raw) - {
            "dry_run", "preview_command_id", "confirmed_never_routed_ids", "eligible_not_sent_ids", "adopt_broker_qty",
            "ignore_broker_excess", "acknowledge_unknown_pnl", "unknown_pnl_loss_debit_usd"}
            or not {"dry_run", "preview_command_id"} <= set(raw)
            or len({"confirmed_never_routed_ids", "eligible_not_sent_ids"} & set(raw)) != 1
            or raw["dry_run"] is not False):
        raise ReconcileRefused("invalid_reconciliation_request")
    # Old apply payloads still pass through the same evidence requirements.
    ids = raw.get("eligible_not_sent_ids", raw.get("confirmed_never_routed_ids"))
    adopted = raw.get("adopt_broker_qty", [])
    ignored = raw.get("ignore_broker_excess", [])
    ack = raw.get("acknowledge_unknown_pnl", False)
    if (any(not isinstance(values, list) or len(values) > MAX_REQUESTS for values in (ids, adopted, ignored))
            or type(ack) is not bool or (not ack and "unknown_pnl_loss_debit_usd" in raw)):
        raise ReconcileRefused("invalid_reconciliation_request")
    confirmed = frozenset(_client_id(value) for value in ids)
    pairs, excluded = (frozenset(_pair(value) for value in values) for values in (adopted, ignored))
    if (len(confirmed) != len(ids) or pairs != set(adopted) or len(pairs) != len(adopted)
            or excluded != set(ignored) or len(excluded) != len(ignored) or pairs & excluded):
        raise ReconcileRefused("invalid_reconciliation_request")
    try:
        preview_id = _uuid(raw["preview_command_id"])
    except (ValueError, TypeError, AttributeError):
        raise ReconcileRefused("invalid_preview_command_id") from None
    debit = raw.get("unknown_pnl_loss_debit_usd") if ack else None
    if ack and not isinstance(debit, str):
        raise ReconcileRefused("invalid_unknown_pnl_loss_debit")
    return False, preview_id, confirmed, pairs, excluded, debit


def _rows(values):
    if not isinstance(values, list) or len(values) >= 500 or not all(isinstance(row, dict) for row in values):
        raise ReconcileRefused("incomplete_broker_inventory")
    return values


def _is_crypto(row):
    asset_class, symbol = row.get("asset_class"), row.get("symbol")
    if not isinstance(symbol, str) or not symbol or asset_class not in BROKER_ASSET_CLASSES:
        raise ReconcileRefused("invalid_broker_inventory")
    if asset_class != "crypto" and "/" in symbol:
        raise ReconcileRefused("ambiguous_broker_asset_class")
    return asset_class == "crypto"


def _broker_inventory(provider):
    # Check all quote currencies here. A crypto order outside the strategy's
    # USD universe still prevents administrative book corrections.
    if any(_is_crypto(row) for row in _rows(provider.open_orders())):
        raise ReconcileRefused("open_broker_crypto_orders")
    positions = {}
    for row in _rows(provider.positions()):
        if _is_crypto(row):
            pair = _pair(row["symbol"])
            if pair in positions or row.get("side", "long") != "long":
                raise ReconcileRefused("ambiguous_broker_crypto_position")
            quantity = _decimal(row.get("qty"))
            available = _decimal(row["qty_available"]) if row.get("qty_available") is not None else None
            if available is not None and available > quantity:
                raise ReconcileRefused("invalid_broker_available_quantity")
            positions[pair] = {"qty": quantity, "available": available}
    return positions


def _journal_inventory(journal, accounting):
    positions, pending = {}, {}
    for position in accounting.positions:
        row, pair, fill = position.payload, position.pair, position.fill
        previous_stop = positions.get(pair, {}).get("stop_price")
        positions[pair] = {**row, "qty": position.qty, "entry": position.entry, "cost_basis_usd": position.basis}
        if not row.get("stop_price") and isinstance(fill, dict) and fill.get("stop_price"):
            positions[pair]["stop_price"] = fill["stop_price"]
        elif not row.get("stop_price") and previous_stop:
            positions[pair]["stop_price"] = previous_stop
    for event in journal.events(run_id=RUN_ID, event_type="crypto_paper_order_requested"):
        payload = event["payload"]
        row = payload.get("request") if isinstance(payload, dict) else None
        if not isinstance(row, dict) or row.get("side") not in {"buy", "sell"}:
            raise ReconcileRefused("unreadable_crypto_journal")
        ident = _client_id(row.get("client_order_id"))
        if any(journal.event_by_key(prefix + ident) for prefix in (
                "crypto-paper-position:", "crypto-paper-not-sent:", "crypto-paper-rejected:")):
            continue
        try:
            requested_at = _time(payload.get("observed_at") or event.get("timestamp"))
        except (AttributeError, ValueError, TypeError):
            requested_at = None
        pending[ident] = {"client_order_id": ident, "pair": _pair(row.get("symbol")), "side": row["side"],
                          "requested_at": requested_at,
                          "broker_ack_in_journal": journal.event_by_key("crypto-paper-ack:" + ident) is not None}
    if len(pending) > MAX_REQUESTS:
        raise ReconcileRefused("reconciliation_request_limit_exceeded")
    return positions, pending, accounting.realized


def _report_key(ident):
    return "crypto-orphan-report:" + ident


def _asset_rules(provider, pairs):
    if not pairs:
        return {}
    try:
        rows = _rows(provider.crypto_assets())
        rules = {}
        ambiguous = set()
        for row in rows:
            if row.get("symbol") not in pairs or row.get("class", row.get("asset_class")) != "crypto":
                continue
            pair = row["symbol"]
            if pair in rules:
                ambiguous.add(pair)
                continue
            rules[pair] = {"increment": _asset_quantity(row.get("min_trade_increment")),
                           "minimum": _asset_quantity(row.get("min_order_size"))}
        return {pair: rule for pair, rule in rules.items() if pair not in ambiguous}
    except (AttributeError, BrokerError, ReconcileRefused, ValueError, TypeError):
        return {}


def _asset_quantity(value):
    try:
        quantity = _decimal(value)
        return quantity if quantity > 0 else None
    except ReconcileRefused:
        return None


def _fee_adoption(held, broker, increment):
    from .crypto_costs import ADOPTION_FEE_TOLERANCE
    if increment is None or not 0 < broker["qty"] < held["qty"] or held["entry"] <= 0:
        return None
    delta = held["qty"] - broker["qty"]
    maximum = held["qty"] * ADOPTION_FEE_TOLERANCE + increment
    if delta > maximum:
        return None
    basis = _decimal(held.get("cost_basis_usd") or held["qty"] * held["entry"])
    if basis <= 0:
        return None
    return {"coin_qty": str(delta), "max_coin_qty": str(maximum), "increment": str(increment),
            "usd_at_entry": str(delta * held["entry"]), "cost_basis_usd": str(basis)}


def _partition_inventory(held, broker, restrictions):
    managed, reserves = {}, {}
    for pair, current in broker.items():
        local_qty = held.get(pair, {}).get("qty", Decimal(0))
        _, prior = restrictions.get(pair, (None, Decimal(0)))
        reserve = min(current["qty"], max(prior, current["qty"] - local_qty))
        held_qty = current["qty"] - reserve
        available = current["available"]
        managed[pair] = {"qty": held_qty, "available": max(Decimal(0), available - reserve)
                         if available is not None else None}
        reserves[pair] = reserve
    return managed, reserves


def _protective_exit_assessment(positions, broker, increments, config, quote_reader, clock, deadline):
    from .crypto_costs import position_stop_bid, round_qty_down
    from .crypto_paper_strategy import protection_decision
    pairs = tuple(pair for pair, pos in positions.items() if pos["qty"] > 0 and broker.get(pair, {}).get("qty", 0) > 0)
    raw_quotes = {}
    if pairs and quote_reader is not None and monotonic() <= deadline:
        try:
            response = quote_reader.latest_quotes(pairs)
            if isinstance(response, dict) and isinstance(response.get("quotes"), dict):
                raw_quotes = response["quotes"]
        except (RuntimeError, TypeError, ValueError, OSError):
            pass
    assessment = []
    moment = clock()
    for pair in pairs:
        position, current = positions[pair], broker[pair]
        quantity = min(position["qty"], current["available"] if current["available"] is not None else current["qty"])
        if pair in increments:
            quantity = round_qty_down(quantity, increments[pair])
        stop = bid = quote_at = None
        fresh = False
        reason = position.get("exit_due") or None
        try:
            stop = position_stop_bid(position)
        except (ArithmeticError, KeyError, ValueError, TypeError):
            pass
        try:
            quote = raw_quotes[pair]
            candidate_bid = _decimal(quote["bp"])
            if not 0 < candidate_bid <= _decimal(quote["ap"]):
                raise ValueError
            stamp = _time(quote["t"])
            age = (moment - stamp).total_seconds()
            if age >= 0:
                bid, quote_at = candidate_bid, stamp.isoformat()
                fresh = age <= config.crypto_max_quote_age_seconds
        except (ArithmeticError, KeyError, AttributeError, ValueError, TypeError):
            pass
        if reason is None and fresh and stop is not None:
            try:
                decision = protection_decision({"pair": pair, "bid": bid}, position, now=moment,
                                               time_and_profit=config.crypto_ranked)
                if decision:
                    reason = decision["reason"]
            except (ArithmeticError, KeyError, ValueError, TypeError):
                fresh = False
        assessment.append({"pair": pair, "qty": str(quantity), "reason": reason or (
                               "protective_exit_not_due" if fresh and stop is not None else "protective_exit_quote_unavailable"),
                           "last_bid": str(bid) if bid is not None else None,
                           "stop": str(stop) if stop is not None else None, "quote_observed_at": quote_at,
                           "quote_fresh": fresh, "pending": reason is not None,
                           "qty_available": str(current["available"]) if current["available"] is not None else None})
    return assessment


def _reconcile(journal, provider, config, command, account_id, now, clock, quote_reader=None):
    proof = sha256(canonical_json(command["request_payload"]).encode()).hexdigest()
    saved = journal.event_by_key(_report_key(command["id"]))
    if saved is not None:
        prior = saved["payload"]
        if (not isinstance(prior, dict) or prior.get("nonce") != command["nonce"]
                or prior.get("owner_id") != command["owner_id"] or prior.get("account_id") != account_id
                or prior.get("intent_hash") != proof):
            raise ReconcileRefused("reconciliation_receipt_identity_conflict")
        return prior["report"]

    report = {"version": 3, "command_id": command["id"], "mode": "paper", "outcome": "refused", "error": None,
              "preview_command_id": None, "orders_placed": 0, "orders": [], "positions": [],
              "pending_request_count": None, "pending_protective_exits": [], "protective_exit_assessment": [],
              "realized_pnl_unknown": None, "realized_pnl_unknown_event_seqs": [],
              "unattributed_realized_loss_usd": None,
              "protective_exits_review_required": True}
    receipt = {"nonce": command["nonce"], "owner_id": command["owner_id"], "account_id": account_id,
               "intent_hash": proof, "report": report}
    try:
        dry_run, preview_id, confirmed, adopt, ignore, debit = _intent(command["request_payload"])
        report.update(dry_run=dry_run, preview_command_id=preview_id)
        if config.mode != "paper":
            raise ReconcileRefused("paper_mode_required")
        assert_paper_broker_url(PAPER_API_HOST)
        binding = journal.event_by_key("observation:account-binding")
        if not binding or binding["payload"] != {"account_id": account_id, "environment": "paper",
                                                "owner_user_id": command["owner_id"]}:
            raise ReconcileRefused("paper_account_binding_required")
        age = (now - _time(command["created_at"])).total_seconds()
        if not -5 <= age <= MAX_REPORT_AGE:
            raise ReconcileRefused("reconciliation_request_expired_or_future")
        latch = journal.latest("kill_switch_changed", "control")
        if not latch or latch["payload"].get("enabled") is not True:
            raise ReconcileRefused("paper_entries_must_be_halted")
        if latch["payload"].get("flatten_requested") is not False:
            raise ReconcileRefused("emergency_flatten_requires_review")
        halt_id = latch["event_id"]
        receipt["halt_id"] = halt_id
        preview_positions = {}
        prior = {}
        if not dry_run:
            preview = journal.event_by_key(_report_key(preview_id))
            pv = preview["payload"] if preview else {}
            prior = pv.get("report") or {}
            if (prior.get("outcome") != "preview" or pv.get("halt_id") != halt_id
                    or pv.get("owner_id") != command["owner_id"] or pv.get("account_id") != account_id
                    or not 0 <= (now - _time(preview["timestamp"])).total_seconds() <= MAX_REPORT_AGE):
                raise ReconcileRefused("fresh_same_account_preview_required")
            preview_missing = {row["client_order_id"] for row in prior["orders"]
                               if row["status"] == "eligible_not_sent"}
            if not confirmed <= preview_missing:
                raise ReconcileRefused("attested_ids_must_be_eligible_in_preview")
            preview_positions = {row["pair"]: row for row in prior["positions"]}
            if any(not preview_positions.get(pair, {}).get("fee_adoption") for pair in adopt):
                raise ReconcileRefused("adoption_requires_eligible_preview")
            if any(preview_positions.get(pair, {}).get("status") != "broker_excess_review_required" for pair in ignore):
                raise ReconcileRefused("excess_requires_eligible_preview")

        deadline = monotonic() + 30
        accounting = replay_crypto_pnl(journal)
        unknown_seqs = list(accounting.unknown_event_seqs)
        unattributed_loss = unattributed_realized_loss(accounting.realized, accounting.itemized_pnl)
        report.update(realized_pnl_unknown=bool(unknown_seqs), realized_pnl_unknown_event_seqs=unknown_seqs,
                      unattributed_realized_loss_usd=str(unattributed_loss))
        broker = _broker_inventory(provider)
        held, pending, realized = _journal_inventory(journal, accounting)
        restrictions = recovered_inventory(journal)
        managed, reserves = _partition_inventory(held, broker, restrictions)
        if len(set(held) | set(broker)) > MAX_REQUESTS:
            raise ReconcileRefused("reconciliation_position_limit_exceeded")
        report["pending_request_count"] = len(pending)
        events, statuses, missing = [], {}, {}
        if debit is not None:
            if not unknown_seqs or prior.get("realized_pnl_unknown_event_seqs") != unknown_seqs:
                raise ReconcileRefused("unknown_pnl_evidence_changed_or_missing")
            try:
                acknowledgment = unknown_pnl_acknowledgment(unknown_seqs, debit, command["id"])
            except (ArithmeticError, TypeError, ValueError):
                raise ReconcileRefused("invalid_unknown_pnl_loss_debit") from None
            events.append((RUN_ID, UNKNOWN_PNL_ACK_EVENT, acknowledgment, "crypto-orphan-pnl-ack:" + command["id"]))
        for ident, row in sorted(pending.items()):
            if monotonic() > deadline:
                raise ReconcileRefused("broker_reconciliation_time_limit")
            # Only a real HTTP 404 may be considered missing. An empty 2xx
            # result or malformed upstream body still has unknown order state.
            found = provider.order_by_client_id(ident, require_object=True)
            if found is not None:
                if (not isinstance(found, dict) or found.get("client_order_id") != ident
                        or _pair(found.get("symbol")) != row["pair"] or found.get("side") != row["side"]):
                    raise ReconcileRefused("invalid_broker_order_identity")
                statuses[ident] = "broker_known_preserved"
            elif row["broker_ack_in_journal"]:
                statuses[ident] = "broker_acknowledged_unavailable"
            else:
                missing[ident] = row
        evidence = verify_missing_requests(provider, journal, missing, now=now, deadline=deadline, account_id=account_id)
        rules = _asset_rules(provider, {pair for pair, pos in broker.items() if pos["qty"] > 0})
        increments = {pair: rule["increment"] for pair, rule in rules.items() if rule["increment"] is not None}
        adjustments = {pair: adjustment for pair, increment in increments.items()
                       if pair in held and (adjustment := _fee_adoption(held[pair], managed[pair], increment)) is not None}
        unresolved_pairs, proof_missing_pairs = set(), set()
        for ident, row in sorted(pending.items()):
            history = evidence.get(ident)
            eligible = history is not None and history["status"] == "eligible_not_sent"
            status = statuses.get(ident, "eligible_not_sent" if eligible else "missing_needs_confirmation")
            if eligible and ident in confirmed:
                status = "marked_not_sent"
                events.append((RUN_ID, "crypto_paper_order_not_sent", {
                    "client_order_id": ident, "reason": "operator_attested_complete_paper_history",
                    "command_id": command["id"], "preview_command_id": preview_id,
                    "evidence": history,
                }, "crypto-paper-not-sent:" + ident))
            if status != "marked_not_sent":
                unresolved_pairs.add(row["pair"])
            if not eligible:
                proof_missing_pairs.add(row["pair"])
            report["orders"].append({**row, "requested_at": row["requested_at"].isoformat() if row["requested_at"] else None,
                                     "status": status, "evidence": history,
                                     **({"position_evidence": "no_sell_evidenced_in_window_and_holding_within_fee_tolerance"}
                                        if eligible and row["side"] == "sell" and row["pair"] in adjustments else {})})

        held_after = dict(held)
        for pair in sorted(set(held) | set(broker)):
            local_qty = held.get(pair, {}).get("qty", Decimal(0))
            broker_qty = broker.get(pair, {}).get("qty", Decimal(0))
            managed_qty = managed.get(pair, {}).get("qty", Decimal(0))
            reserve = reserves.get(pair, Decimal(0))
            previous_status, previous_reserve = restrictions.get(pair, (None, Decimal(0)))
            adjustment = adjustments.get(pair) if pair not in proof_missing_pairs else None
            realized_unknown = False
            if pair in adopt:
                before = preview_positions[pair]
                if (not adjustment or pair in unresolved_pairs or str(local_qty) != before["journal_qty"]
                        or str(broker_qty) != before["broker_qty"] or adjustment != before["fee_adoption"]
                        or reserve != Decimal(before.get("quarantined_broker_qty", "0"))):
                    raise ReconcileRefused("adoption_evidence_changed_or_unresolved")
                status = "adopted_broker_qty"
                keep = ("opened_at", "stop_price", "min_order_size", "sell_anchor", "exit_due", "retry_after")
                adopted = {key: held[pair][key] for key in keep if key in held[pair]}
                adopted.update(pair=pair, qty=str(managed_qty), entry=str(held[pair]["entry"]), realized_pnl=str(realized),
                               cost_basis_usd=adjustment["cost_basis_usd"], fee_adjustment=adjustment,
                               reason="operator_attested_fee_adjustment", command_id=command["id"])
                events.append((RUN_ID, "crypto_paper_position", adopted, "crypto-orphan-adopt:" + command["id"] + ":" + pair))
                held_after[pair] = {**adopted, "qty": managed_qty, "entry": held[pair]["entry"]}
            elif pair in ignore:
                before = preview_positions[pair]
                if (managed_qty != local_qty or reserve <= 0 or pair in unresolved_pairs
                        or str(broker_qty) != before["broker_qty"] or str(local_qty) != before["journal_qty"]
                        or str(reserve) != before.get("quarantined_broker_qty")):
                    raise ReconcileRefused("excess_evidence_changed_or_unresolved")
                status = "broker_excess_ignored"
            elif broker_qty > 0:
                minimum = rules.get(pair, {}).get("minimum")
                if managed_qty < local_qty:
                    status = "position_mismatch_review_required"
                elif reserve == 0:
                    status = "retained"
                elif minimum is not None and reserve < minimum:
                    status = "broker_dust_ignored"
                elif previous_status == "broker_excess_ignored" and reserve <= previous_reserve:
                    status = "broker_excess_ignored"
                else:
                    status = "broker_excess_review_required"
            elif local_qty == 0:
                status = "flat"
            elif pair in unresolved_pairs:
                status = "unresolved_request_preserved"
            else:
                status = "would_reconcile_flat" if dry_run else "reconciled_flat"
                realized_unknown = True
                if not dry_run:
                    events.append((RUN_ID, "crypto_paper_position", {
                        "pair": pair, "qty": "0", "entry": "0", "realized_pnl": str(realized),
                        "reason": "reconciled_flat", "command_id": command["id"], "realized_pnl_unknown": True,
                    }, "crypto-orphan-flat:" + command["id"] + ":" + pair))
                    events.append((RUN_ID, "crypto_paper_realized_pnl_unknown", {
                        "pair": pair, "reason": "unexplained_broker_flat", "command_id": command["id"],
                    }, "crypto-orphan-unknown-pnl:" + command["id"] + ":" + pair))
                    held_after.pop(pair, None)
            report["positions"].append({"pair": pair, "journal_qty": str(local_qty), "broker_qty": str(broker_qty),
                                        "status": status, "fee_adoption": adjustment,
                                        "quarantined_broker_qty": str(reserve), "broker_managed_qty": str(managed_qty),
                                        "realized_pnl_unknown": realized_unknown})

        assessed_pairs = {row["pair"] for row in report["positions"]}
        if adopt - assessed_pairs:
            raise ReconcileRefused("adoption_evidence_changed_or_unresolved")
        if ignore - assessed_pairs:
            raise ReconcileRefused("excess_evidence_changed_or_unresolved")
        blocked_exits = {row["pair"] for row in report["positions"] if row["status"] in SELL_REVIEW_STATUSES}
        assessment = _protective_exit_assessment({pair: pos for pair, pos in held_after.items() if pair not in blocked_exits},
                                                 managed, increments, config, quote_reader, clock, deadline)
        if _broker_inventory(provider) != broker or monotonic() > deadline:
            raise ReconcileRefused("broker_inventory_changed_or_stale")
        unresolved = sum(row["status"] != "marked_not_sent" for row in report["orders"])
        mismatches = sum(row["status"] in SELL_REVIEW_STATUSES | {"broker_excess_review_required"}
                         for row in report["positions"])
        if debit is not None:
            report.update(acknowledged_unknown_pnl_event_seqs=unknown_seqs,
                          unknown_pnl_loss_debit_usd=acknowledgment["loss_debit_usd"],
                          realized_pnl_unknown_event_seqs=[])
        report.update(outcome="preview" if dry_run else "applied", observed_at=clock().isoformat(),
                      remaining_order_count=unresolved, position_review_count=mismatches,
                      pending_protective_exits=[row for row in assessment if row["pending"]],
                      protective_exit_assessment=assessment,
                      realized_pnl_unknown=bool(report["realized_pnl_unknown_event_seqs"]) or any(
                          row["realized_pnl_unknown"] for row in report["positions"]),
                      remaining_review_required=bool(unresolved or mismatches),
                      protective_exits_review_required=bool(unresolved or blocked_exits))
        events.append(("control", REPORT_EVENT, receipt, _report_key(command["id"])))
        if not journal.append_while_halted(events, halt_id=halt_id, timestamp=report["observed_at"]):
            raise ReconcileRefused("paper_halt_changed_during_reconciliation")
    except Exception as exc:
        # Intent/provider errors never include raw response bodies in the report.
        if "acknowledged_unknown_pnl_event_seqs" in report:
            outstanding = report.pop("acknowledged_unknown_pnl_event_seqs")
            report.pop("unknown_pnl_loss_debit_usd")
            report.update(realized_pnl_unknown=True, realized_pnl_unknown_event_seqs=outstanding)
        report.update(outcome="refused", error=str(exc) if isinstance(exc, ReconcileRefused) else "reconciliation_unavailable",
                      orders=[], positions=[], observed_at=clock().isoformat(), remaining_order_count=None,
                      position_review_count=None, remaining_review_required=True,
                      protective_exits_review_required=True,
                      pending_protective_exits=[], protective_exit_assessment=[])
        journal.append("control", REPORT_EVENT, receipt,
                       key=_report_key(command["id"]), timestamp=report["observed_at"])
    return report


def recovery_blocks_orders(reports):
    """Recovery keeps execution and resumes off except for a proved empty legacy queue."""
    return reports not in ([], [{"outcome": SCHEMA_MISSING, "legacy_queue_empty": True}])


def _poll_recovery(publisher, selector):
    from .publisher import PublisherError

    params = {**selector, "order": "created_at.asc", "limit": "1", "select": COMMAND_COLUMNS}
    try:
        return publisher.request("GET", "paper_commands", params), None
    except PublisherError as exc:
        if exc.code != SCHEMA_MISSING:
            raise
    # The old projection cannot execute recovery. An empty owner/kind/status
    # result proves this cycle has no correction to defer a regular resume for.
    try:
        legacy = publisher.request("GET", "paper_commands", {**params, "select": LEGACY_COMMAND_COLUMNS})
    except Exception:
        legacy = None
    return None, {"outcome": SCHEMA_MISSING, "legacy_queue_empty": isinstance(legacy, list) and not legacy}


def process_commands(publisher, journal, provider, config, *, account_id, clock, before_publish, quote_reader=None):
    """Reconcile at most one owner-scoped command and replay receipts on lost acknowledgement."""
    try:
        selector = {"owner_id": "eq." + publisher.owner, "kind": "eq." + RECONCILE_KIND, "status": "eq.queued"}
        rows, compatibility = _poll_recovery(publisher, selector)
        if compatibility is not None:
            return [compatibility]
        if not isinstance(rows, list) or len(rows) > 1:
            raise ValueError
        if not rows:
            return []
        command = rows[0]
        if (not isinstance(command, dict) or set(command) != set(COMMAND_COLUMNS.split(","))
                or _uuid(command["owner_id"]) != publisher.owner or command["kind"] != RECONCILE_KIND
                or command["status"] != "queued" or any(command[field] is not None for field in (
                    "acknowledged_at", "error", "result"))):
            raise ValueError
        ident, nonce = _uuid(command["id"]), _uuid(command["nonce"])
        report = _reconcile(journal, provider, config, command, account_id, clock(), clock, quote_reader)
        print("Paper crypto reconciliation " + json.dumps(report, ensure_ascii=True, sort_keys=True), flush=True)
        try:
            before_publish(report)
        except Exception:
            return [{**report, "publication": "pending"}]
        status = "failed" if report["error"] else "acknowledged"
        ack_at = clock().isoformat()
        updated = publisher.request("PATCH", "paper_commands", {
            **selector, "id": "eq." + ident, "nonce": "eq." + nonce, "select": COMMAND_COLUMNS,
        }, {"status": status, "acknowledged_at": ack_at, "error": report["error"], "result": report},
            prefer="return=representation")
        if (not isinstance(updated, list) or len(updated) != 1 or not isinstance(updated[0], dict)
                or any(updated[0].get(field) != command[field] for field in (
                    "id", "nonce", "kind", "owner_id", "request_payload"))
                or updated[0].get("status") != status or updated[0].get("error") != report["error"]
                or updated[0].get("result") != report or _time(updated[0]["acknowledged_at"]) != _time(ack_at)):
            raise ValueError
        return [report]
    except Exception:
        return [{"outcome": "reconcile_channel_unavailable"}]
