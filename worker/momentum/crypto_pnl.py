"""Replay the paper crypto book and its operator-attested accounting debits."""
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from heapq import merge
from operator import itemgetter
from uuid import UUID

from .crypto_discovery import is_usd_crypto_pair
from .risk import MAX_PAPER_DAILY_LOSS


POSITION_EVENT = "crypto_paper_position"
UNKNOWN_PNL_EVENT = "crypto_paper_realized_pnl_unknown"
UNKNOWN_PNL_ACK_EVENT = "crypto_paper_unknown_pnl_acknowledged"
MIN_UNKNOWN_PNL_DEBIT = MAX_PAPER_DAILY_LOSS
RUN_ID = "crypto-paper"


@dataclass(frozen=True)
class CryptoPositionEvent:
    seq: int
    payload: dict
    pair: str
    qty: Decimal
    entry: Decimal
    basis: Decimal
    timestamp: str
    retry_after: datetime | None
    fill: dict


@dataclass
class CryptoPnlReplay:
    positions: list[CryptoPositionEvent] = field(default_factory=list)
    realized: Decimal = Decimal(0)
    itemized_pnl: Decimal = Decimal(0)
    realized_by_day: dict[date, Decimal] = field(default_factory=dict)
    loss_debits_by_day: dict[date, Decimal] = field(default_factory=dict)
    unknown_event_seqs: tuple[int, ...] = ()


def _number(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("invalid crypto position or P&L amount")
    return number


def _timestamp(value):
    if not isinstance(value, str):
        raise ValueError("invalid crypto journal timestamp")
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.utcoffset() is None:
        raise ValueError("crypto journal timestamp must include timezone")
    return moment


def _position_amounts(payload):
    qty = _number(payload["qty"])
    entry = _number(payload.get("entry", "0"))
    basis = _number(payload["cost_basis_usd"]) if "cost_basis_usd" in payload else qty * entry
    if (min(qty, entry, basis) < 0 or (qty > 0 and (entry == 0 or basis == 0))
            or (qty == 0 and basis != 0)):
        raise ValueError("invalid crypto position")
    return qty, entry, basis


def fill_pnl_attribution(fill, observed_at):
    """Return the itemized amount and its verified broker UTC fill day."""
    pnl = _number(fill["pnl"])
    try:
        observed = _timestamp(observed_at)
        filled = _timestamp(fill.get("filled_at"))
        if filled <= observed:
            return pnl, filled.astimezone(timezone.utc).date()
    except (OverflowError, ValueError):
        pass
    # An undated loss stays in the conservative unitemized ledger balance.
    return max(pnl, Decimal(0)), None


def unknown_pnl_acknowledgment(event_seqs, loss_debit_usd, command_id):
    """Validate the debit and exact past-event scope before journaling."""
    if (not isinstance(event_seqs, (list, tuple)) or not event_seqs
            or any(type(seq) is not int or seq <= 0 for seq in event_seqs)
            or sorted(set(event_seqs)) != list(event_seqs)):
        raise ValueError("invalid_unknown_pnl_event_scope")
    if (not isinstance(loss_debit_usd, str) or len(loss_debit_usd) > 24
            or not isinstance(command_id, str) or str(UUID(command_id)) != command_id):
        raise ValueError("invalid_unknown_pnl_acknowledgment")
    try:
        debit = _number(loss_debit_usd)
        if (debit < MIN_UNKNOWN_PNL_DEBIT or debit > 10**18
                or debit.as_tuple().exponent < -2):
            raise ValueError
    except (ArithmeticError, ValueError):
        raise ValueError("invalid_unknown_pnl_debit_amount") from None
    return {"covered_event_seqs": list(event_seqs), "loss_debit_usd": format(debit, ".2f"),
            "command_id": command_id}


def unattributed_realized_loss(realized, itemized_pnl):
    """Return the signed loss carried across UTC days from unitemized P&L."""
    return min(Decimal(0), realized - itemized_pnl)


def realized_risk_pnl(realized, itemized_pnl, realized_by_day, loss_debits_by_day, day):
    known_today = realized_by_day.get(day, Decimal(0))
    unattributed_loss = unattributed_realized_loss(realized, itemized_pnl)
    debit = loss_debits_by_day.get(day, Decimal(0))
    # Confirmed gains must not finance an override of the debit-day halt.
    return (min(known_today, Decimal(0)) if debit else known_today) + unattributed_loss - debit


def _replay_position(event, state, unknown):
    seq, row = event["seq"], event["payload"]
    if not isinstance(row, dict) or row.get("_quarantined") or not is_usd_crypto_pair(row.get("pair")):
        unknown.add(seq)
        return
    try:
        qty, entry, basis = _position_amounts(row)
    except (ArithmeticError, ValueError, TypeError, KeyError):
        unknown.add(seq)
        return

    # An invalid accounting field does not erase a known inventory snapshot.
    retry_after = None
    if row.get("retry_after"):
        try:
            retry_after = _timestamp(row["retry_after"])
        except ValueError:
            unknown.add(seq)
    if row.get("realized_pnl") is not None:
        try:
            state.realized = _number(row["realized_pnl"])
        except (ArithmeticError, ValueError):
            unknown.add(seq)
    fill = row.get("fill")
    if fill is None:
        fill = {}
    elif not isinstance(fill, dict):
        unknown.add(seq)
        fill = {}
    if fill.get("side") == "sell" and "pnl" in fill:
        try:
            pnl, day = fill_pnl_attribution(fill, event["timestamp"])
            state.itemized_pnl += pnl
            if day is not None:
                state.realized_by_day[day] = state.realized_by_day.get(day, Decimal(0)) + pnl
        except (ArithmeticError, ValueError, KeyError):
            unknown.add(seq)
    if row.get("realized_pnl_unknown"):
        unknown.add(seq)
    state.positions.append(CryptoPositionEvent(seq, row, row["pair"], qty, entry, basis,
                                               event["timestamp"], retry_after, fill))


def _replay_acknowledgment(event, state, unknown):
    row = event["payload"]
    try:
        acknowledgment = unknown_pnl_acknowledgment(row["covered_event_seqs"], row["loss_debit_usd"], row["command_id"])
        covered = set(acknowledgment["covered_event_seqs"])
        day = _timestamp(event["timestamp"]).astimezone(timezone.utc).date()
        if not covered <= unknown:
            return
        debit = Decimal(acknowledgment["loss_debit_usd"])
    except (OverflowError, TypeError, ValueError, KeyError):
        return
    state.loss_debits_by_day[day] = state.loss_debits_by_day.get(day, Decimal(0)) + debit
    unknown.difference_update(covered)


def replay_crypto_pnl(journal):
    """One source of truth for loop and recovery, including legacy position rows."""
    state = CryptoPnlReplay()
    if journal is None:
        return state
    events = merge(journal.events(event_type=POSITION_EVENT), journal.events(event_type=UNKNOWN_PNL_EVENT),
                   journal.events(RUN_ID, event_type=UNKNOWN_PNL_ACK_EVENT), key=itemgetter("seq"))
    unknown = set()
    for event in events:
        if event["event_type"] == POSITION_EVENT:
            _replay_position(event, state, unknown)
        elif event["event_type"] == UNKNOWN_PNL_EVENT:
            unknown.add(event["seq"])
        else:
            _replay_acknowledgment(event, state, unknown)
    state.unknown_event_seqs = tuple(sorted(unknown))
    return state
