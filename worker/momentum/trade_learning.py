"""Durable execution evidence for paper AI decisions; never an entry gate.

Broker acknowledgments are not fills. Cumulative filled quantity/average price
become idempotent incremental executions. FIFO matches from those executions
carry gross P&L only until an authoritative accounting ledger supplies fees.
The prompt sees bounded relevant examples; SQLite keeps the complete history.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import sqlite3


PROMPT_EXAMPLES = 20


def _number(value, *, positive=False, nonnegative=False):
    if value is None or isinstance(value, bool):
        raise ValueError("invalid_numeric_evidence")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError("invalid_numeric_evidence") from None
    if not result.is_finite() or (positive and result <= 0) or (nonnegative and result < 0):
        raise ValueError("invalid_numeric_evidence")
    return result


def _amount(value):
    return format(value.normalize(), "f") if value else "0"


def _stamp(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            raise ValueError("invalid_evidence_timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("invalid_evidence_timestamp")
    return parsed.astimezone(timezone.utc).isoformat()


def _market(value, symbol=""):
    literal = str(value or "").lower()
    if literal in {"crypto", "spot_crypto", "cryptocurrency"}:
        return "crypto"
    if literal in {"stock", "stocks", "equity", "equities", "us_equity"}:
        return "stocks"
    if literal in {"forex", "fx"}:
        return "forex"
    return "crypto" if "/" in symbol else "stocks"


def _symbol(value, market=None):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid_evidence_symbol")
    symbol = value.strip().upper()
    if market == "crypto" and "/" not in symbol and symbol.endswith("USD"):
        symbol = symbol[:-3] + "/USD"
    limit = 36 if market == "crypto" or (market is None and "/" in symbol) else 32
    if len(symbol) > limit or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789./_-" for c in symbol):
        raise ValueError("invalid_evidence_symbol")
    return symbol


def _safe(value, depth=0):
    """Keep observation/decision evidence, excluding credential-like fields."""
    if depth > 10:
        return None
    if isinstance(value, dict):
        return {str(k): _safe(v, depth + 1) for k, v in value.items()
                if not any(word in str(k).lower() for word in ("secret", "token", "api_key", "authorization", "password"))}
    if isinstance(value, (list, tuple)):
        return [_safe(v, depth + 1) for v in value]
    if isinstance(value, Decimal):
        return _amount(value) if value.is_finite() else None
    if isinstance(value, datetime):
        return _stamp(value)
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and abs(value) != float("inf") else None
    return str(value)


def _json(value):
    return json.dumps(_safe(value), sort_keys=True, separators=(",", ":"), allow_nan=False)


def _prompt_value(value, depth=0):
    """Bound only the prompt projection; stored evidence is retained in full."""
    if depth > 6:
        return None
    if isinstance(value, dict):
        return {k: _prompt_value(v, depth + 1) for k, v in list(value.items())[:32]}
    if isinstance(value, list):
        return [_prompt_value(item, depth + 1) for item in value[:32]]
    if isinstance(value, str):
        return value[:1200]
    return value


def _fill_sort_key(row):
    try:
        return _stamp(row.get("filled_at") or row.get("updated_at"))
    except (AttributeError, ValueError, TypeError):
        return ""


def _digest(value):
    return sha256(_json(value).encode()).hexdigest()


def _context(record):
    return _safe({key: record[key] for key in (
        "intent", "source", "context", "features", "reason", "rationale", "decision_id",
    ) if key in record})


class ExecutionLearningMemory:
    def __init__(self, directory):
        folder = Path(directory)
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / "trade_learning.sqlite3"
        with self._db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS orders (
                    order_key TEXT PRIMARY KEY, broker_id TEXT, client_order_id TEXT,
                    symbol TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL,
                    cumulative_qty TEXT NOT NULL, cumulative_notional TEXT NOT NULL,
                    updated_at TEXT NOT NULL, context TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS orders_broker_id ON orders(broker_id)
                    WHERE broker_id IS NOT NULL;
                CREATE UNIQUE INDEX IF NOT EXISTS orders_client_id ON orders(client_order_id)
                    WHERE client_order_id IS NOT NULL;
                CREATE TABLE IF NOT EXISTS cumulative_fills (
                    order_key TEXT NOT NULL, quantity TEXT NOT NULL, notional TEXT NOT NULL,
                    PRIMARY KEY(order_key,quantity)
                );
                CREATE TABLE IF NOT EXISTS fills (
                    fill_id TEXT PRIMARY KEY, order_key TEXT NOT NULL,
                    symbol TEXT NOT NULL, market TEXT NOT NULL, side TEXT NOT NULL,
                    quantity TEXT NOT NULL, price TEXT NOT NULL, filled_at TEXT NOT NULL,
                    unmatched_quantity TEXT NOT NULL, context TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS lots (
                    fill_id TEXT PRIMARY KEY, order_key TEXT NOT NULL,
                    symbol TEXT NOT NULL, market TEXT NOT NULL, remaining_qty TEXT NOT NULL,
                    price TEXT NOT NULL, opened_at TEXT NOT NULL, context TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS outcomes (
                    outcome_key TEXT PRIMARY KEY, source TEXT NOT NULL, match_id TEXT NOT NULL,
                    symbol TEXT NOT NULL, market TEXT NOT NULL, quantity TEXT NOT NULL,
                    entry_price TEXT NOT NULL, exit_price TEXT NOT NULL, gross_pnl TEXT NOT NULL,
                    fees TEXT, net_pnl TEXT, fee_complete INTEGER NOT NULL,
                    cost_basis TEXT NOT NULL, closed_at TEXT NOT NULL,
                    entry_reference TEXT, exit_reference TEXT, context TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ledger_revisions (
                    evidence_hash TEXT PRIMARY KEY, match_id TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS decisions (
                    decision_key TEXT PRIMARY KEY, client_order_id TEXT, symbol TEXT,
                    market TEXT, observed_at TEXT, payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS outcome_scope ON outcomes(market, symbol, closed_at);
                CREATE INDEX IF NOT EXISTS lot_scope ON lots(market, symbol, opened_at);
                INSERT OR IGNORE INTO cumulative_fills SELECT order_key,cumulative_qty,cumulative_notional FROM orders;
            """)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(str(self.path), timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA synchronous=FULL")
        try:
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def record_decision(self, record):
        """Persist a real decision/context for later linkage by client order ID."""
        if not isinstance(record, dict):
            raise ValueError("invalid_decision_record")
        if record.get("mode", record.get("environment", "paper")) != "paper":
            raise ValueError("live_learning_evidence_refused")
        payload = _safe(record)
        symbol = _symbol(record["symbol"], _market(record.get("asset_class", record.get("market")),
                                                  str(record["symbol"]))) if record.get("symbol") else None
        market = _market(record.get("asset_class", record.get("market")), symbol or "")
        stamp = record.get("observed_at", record.get("timestamp"))
        stamp = _stamp(stamp) if stamp else None
        key = str(record.get("decision_id") or record.get("id") or _digest(payload))
        with self._db() as db:
            cursor = db.execute("INSERT OR IGNORE INTO decisions VALUES(?,?,?,?,?,?)", (
                key, record.get("client_order_id"), symbol, market, stamp, _json(payload)))
        return {"recorded": bool(cursor.rowcount), "decision_id": key}

    def record_confirmed_fills(self, records):
        """Ingest cumulative broker order fills, not requested order quantities."""
        if not isinstance(records, (list, tuple)):
            raise ValueError("confirmed_fills_must_be_records")
        result = {"accepted": 0, "duplicates": 0, "ignored": 0, "rejected": 0, "errors": []}
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            # Preserve chronology within a broker batch. Invalid timestamps are
            # rejected by _record_fill instead of acquiring an invented time.
            ordered = sorted(records, key=_fill_sort_key)
            for record in ordered:
                db.execute("SAVEPOINT evidence_row")
                try:
                    status = self._record_fill(db, record)
                    result[status] += 1
                    db.execute("RELEASE evidence_row")
                except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    db.execute("ROLLBACK TO evidence_row")
                    db.execute("RELEASE evidence_row")
                    result["rejected"] += 1
                    result["errors"].append(str(exc) if isinstance(exc, ValueError) else "invalid_fill_record")
        return result

    def _record_fill(self, db, row):
        if not isinstance(row, dict):
            raise ValueError("invalid_fill_record")
        if row.get("mode", row.get("environment", "paper")) != "paper":
            raise ValueError("live_learning_evidence_refused")
        qty = _number(row.get("filled_qty"), nonnegative=True)
        if qty == 0:
            return "ignored"
        if str(row.get("status", "")).lower() == "rejected":
            raise ValueError("rejected_order_cannot_be_fill_evidence")
        price = _number(row.get("filled_avg_price"), positive=True)
        stamp = _stamp(row.get("filled_at") or row.get("updated_at"))
        if stamp > datetime.now(timezone.utc).isoformat():
            raise ValueError("future_fill_evidence")
        if row.get("created_at") and stamp < _stamp(row["created_at"]):
            raise ValueError("fill_precedes_order_creation")
        if row.get("filled_at") and row.get("updated_at") and stamp > _stamp(row["updated_at"]):
            raise ValueError("fill_follows_broker_update")
        raw_symbol = _symbol(row.get("symbol"), _market(row.get("asset_class", row.get("market")),
                                                       str(row.get("symbol") or "")))
        market = _market(row.get("asset_class", row.get("market")), raw_symbol)
        symbol = _symbol(raw_symbol, market)
        side = str(row.get("side", "")).lower()
        if side not in {"buy", "sell"}:
            raise ValueError("invalid_fill_side")
        broker = row.get("id") or row.get("broker_order_id")
        client = row.get("client_order_id")
        if not broker and not client:
            raise ValueError("fill_order_identity_missing")
        broker, client = str(broker) if broker else None, str(client) if client else None
        existing = db.execute("SELECT * FROM orders WHERE broker_id=? OR client_order_id=?",
                              (broker, client)).fetchall()
        if len(existing) > 1:
            raise ValueError("conflicting_order_identities")
        previous = existing[0] if existing else None
        order_key = previous["order_key"] if previous else ("broker:" + broker if broker else "client:" + client)
        notional = qty * price
        old_qty = _number(previous["cumulative_qty"]) if previous else Decimal(0)
        old_notional = _number(previous["cumulative_notional"]) if previous else Decimal(0)
        if previous:
            if (previous["symbol"], previous["market"], previous["side"]) != (symbol, market, side):
                raise ValueError("conflicting_order_identity")
            if broker and previous["broker_id"] and broker != previous["broker_id"]:
                raise ValueError("conflicting_broker_order_id")
            if client and previous["client_order_id"] and client != previous["client_order_id"]:
                raise ValueError("conflicting_client_order_id")
            snapshot = db.execute("SELECT notional FROM cumulative_fills WHERE order_key=? AND quantity=?",
                                  (order_key, _amount(qty))).fetchone()
            if snapshot:
                if _number(snapshot["notional"]) != notional:
                    raise ValueError("cumulative_fill_correction_requires_reconciliation")
                # Broker identity may arrive after a previously reconciled
                # client-ID record; attach it without counting a second fill.
                db.execute("UPDATE orders SET broker_id=COALESCE(broker_id,?),"
                           "client_order_id=COALESCE(client_order_id,?) WHERE order_key=?",
                           (broker, client, order_key))
                return "duplicates"
            if qty < old_qty or (qty == old_qty and notional != old_notional):
                raise ValueError("cumulative_fill_correction_requires_reconciliation")
            if qty == old_qty:
                return "duplicates"
            if stamp < previous["updated_at"]:
                raise ValueError("out_of_order_cumulative_fill")
        delta_qty, delta_notional = qty - old_qty, notional - old_notional
        if delta_qty <= 0 or delta_notional <= 0:
            raise ValueError("inconsistent_cumulative_fill_notional")
        delta_price = delta_notional / delta_qty
        context = json.loads(previous["context"]) if previous else {}
        linked = db.execute("SELECT payload FROM decisions WHERE client_order_id=? ORDER BY rowid DESC LIMIT 1",
                            (client,)).fetchone() if client else None
        if linked:
            context["decision"] = json.loads(linked["payload"])
        context.update(_context(row))
        db.execute("INSERT INTO orders VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(order_key) DO UPDATE SET "
                   "broker_id=COALESCE(excluded.broker_id,orders.broker_id),"
                   "client_order_id=COALESCE(excluded.client_order_id,orders.client_order_id),"
                   "cumulative_qty=excluded.cumulative_qty,cumulative_notional=excluded.cumulative_notional,"
                   "updated_at=excluded.updated_at,context=excluded.context", (
            order_key, broker, client, symbol, market, side, _amount(qty), _amount(notional), stamp, _json(context)))
        fill_id = _digest([order_key, _amount(qty)])
        db.execute("INSERT INTO fills VALUES(?,?,?,?,?,?,?,?,?,?)", (
            fill_id, order_key, symbol, market, side, _amount(delta_qty), _amount(delta_price),
            stamp, "0", _json(context)))
        db.execute("INSERT INTO cumulative_fills VALUES(?,?,?)", (order_key, _amount(qty), _amount(notional)))
        if side == "buy":
            db.execute("INSERT INTO lots VALUES(?,?,?,?,?,?,?,?)", (
                fill_id, order_key, symbol, market, _amount(delta_qty), _amount(delta_price), stamp, _json(context)))
        else:
            remaining = delta_qty
            lots = db.execute("SELECT * FROM lots WHERE symbol=? AND market=? AND opened_at<=? "
                              "ORDER BY opened_at,rowid", (symbol, market, stamp)).fetchall()
            for lot in lots:
                available = _number(lot["remaining_qty"], nonnegative=True)
                if not remaining or not available:
                    continue
                matched = min(remaining, available)
                entry_price = _number(lot["price"], positive=True)
                gross = matched * (delta_price - entry_price)
                match_id = _digest([fill_id, lot["fill_id"]])
                details = {"entry": json.loads(lot["context"]), "exit": context}
                db.execute("INSERT INTO outcomes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                    "fifo:" + match_id, "broker_fill_fifo", match_id, symbol, market,
                    _amount(matched), _amount(entry_price), _amount(delta_price), _amount(gross),
                    None, None, 0, "verified_fills_fifo_fees_unknown", stamp,
                    lot["order_key"], order_key, _json(details)))
                db.execute("UPDATE lots SET remaining_qty=? WHERE fill_id=?",
                           (_amount(available - matched), lot["fill_id"]))
                remaining -= matched
            if remaining:
                # Do not manufacture an opening cost basis or later use a buy
                # to retroactively turn this unmatched sell into a win/loss.
                db.execute("UPDATE fills SET unmatched_quantity=? WHERE fill_id=?",
                           (_amount(remaining), fill_id))
        return "accepted"

    def record_accounting_snapshot(self, ledger):
        if hasattr(ledger, "to_dict"):
            ledger = ledger.to_dict()
        if not isinstance(ledger, dict) or not isinstance(ledger.get("matches", []), list):
            raise ValueError("invalid_accounting_snapshot")
        if ledger.get("environment", ledger.get("mode", "paper")) != "paper":
            raise ValueError("live_learning_evidence_refused")
        result = {"accepted": 0, "duplicates": 0, "rejected": 0, "errors": []}
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            for row in ledger.get("matches", []):
                db.execute("SAVEPOINT ledger_row")
                try:
                    status = self._record_match(db, row, ledger)
                    result[status] += 1
                    db.execute("RELEASE ledger_row")
                except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
                    db.execute("ROLLBACK TO ledger_row")
                    db.execute("RELEASE ledger_row")
                    result["rejected"] += 1
                    result["errors"].append(str(exc) if isinstance(exc, ValueError) else "invalid_ledger_match")
        return result

    def _record_match(self, db, row, ledger):
        if not isinstance(row, dict) or not row.get("match_id"):
            raise ValueError("ledger_match_identity_missing")
        match_id = str(row["match_id"])
        symbol = _symbol(row.get("symbol"), _market(row.get("asset_class", ledger.get("asset_class")),
                                                   str(row.get("symbol") or "")))
        market = _market(row.get("asset_class", ledger.get("asset_class")), symbol)
        symbol = _symbol(symbol, market)
        qty = _number(row.get("quantity"), positive=True)
        entry, exit_price = (_number(row.get(key), positive=True) for key in ("entry_price", "exit_price"))
        gross = _number(row.get("gross_pnl"))
        if abs(gross - qty * (exit_price - entry)) > Decimal("0.00000001"):
            raise ValueError("ledger_gross_pnl_inconsistent")
        complete = row.get("fee_allocation_complete") is True
        fees = _number(row.get("fees"), nonnegative=True) if complete else None
        net = _number(row.get("net_pnl")) if complete else None
        if complete and abs(net - (gross - fees)) > Decimal("0.00000001"):
            raise ValueError("ledger_net_pnl_inconsistent")
        basis = str(row.get("cost_basis") or ledger.get("cost_basis") or "authoritative_ledger")
        stamp = _stamp(row.get("closed_at") or row.get("filled_at") or ledger.get("as_of"))
        if stamp > datetime.now(timezone.utc).isoformat():
            raise ValueError("future_ledger_outcome")
        if row.get("opened_at") and _stamp(row["opened_at"]) > stamp:
            raise ValueError("ledger_exit_precedes_entry")
        details = _context(row)
        details["ledger_source"] = ledger.get("source")
        # Preserve the original Gemini observation/reason when the accounting
        # match describes the same verified fill outcome. No nearest-price or
        # nearest-time guess is used to attach a decision to another trade.
        aligned = db.execute("SELECT context FROM outcomes WHERE source='broker_fill_fifo' "
                             "AND symbol=? AND market=? AND quantity=? AND entry_price=? "
                             "AND exit_price=? AND closed_at=?", (
                                 symbol, market, _amount(qty), _amount(entry), _amount(exit_price), stamp)).fetchall()
        if len(aligned) == 1:
            details = {**json.loads(aligned[0]["context"]), **details}
        payload = {**_safe(row), "cost_basis": basis, "closed_at": stamp, "fee_allocation_complete": complete}
        evidence_hash = _digest(payload)
        if db.execute("SELECT 1 FROM ledger_revisions WHERE evidence_hash=?", (evidence_hash,)).fetchone():
            return "duplicates"
        previous = db.execute("SELECT * FROM outcomes WHERE outcome_key=?", ("ledger:" + match_id,)).fetchone()
        if previous and (previous["symbol"], previous["quantity"], previous["entry_price"], previous["exit_price"],
                         previous["gross_pnl"]) != (symbol, _amount(qty), _amount(entry), _amount(exit_price), _amount(gross)):
            raise ValueError("ledger_match_correction_requires_reconciliation")
        # An incomplete refresh cannot erase previously verified fee evidence.
        if previous and previous["fee_complete"] and not complete:
            return "duplicates"
        db.execute("INSERT INTO ledger_revisions VALUES(?,?,?)", (evidence_hash, match_id, _json(payload)))
        db.execute("INSERT INTO outcomes VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                   "ON CONFLICT(outcome_key) DO UPDATE SET fees=excluded.fees,net_pnl=excluded.net_pnl,"
                   "fee_complete=excluded.fee_complete,cost_basis=excluded.cost_basis,context=excluded.context", (
            "ledger:" + match_id, "authoritative_ledger", match_id, symbol, market, _amount(qty),
            _amount(entry), _amount(exit_price), _amount(gross), _amount(fees) if fees is not None else None,
            _amount(net) if net is not None else None, int(complete), basis, stamp,
            row.get("entry_execution_id") or row.get("entry_order_id"),
            row.get("exit_execution_id") or row.get("exit_order_id"), _json(details)))
        return "accepted"

    @staticmethod
    def _totals(rows):
        gross = sum((_number(row["gross_pnl"]) for row in rows), Decimal(0))
        known = [row for row in rows if row["fee_complete"] and row["net_pnl"] is not None]
        net = sum((_number(row["net_pnl"]) for row in known), Decimal(0))
        fees = sum((_number(row["fees"]) for row in known), Decimal(0))
        complete = bool(rows) and len(known) == len(rows)
        net_values = [_number(row["net_pnl"]) for row in known]
        gross_values = [_number(row["gross_pnl"]) for row in rows]
        return {"sample_count": len(rows), "sample_unit": "matched_lot_outcomes",
                "gross_pnl": _amount(gross), "net_pnl": _amount(net) if complete else None,
                "known_net_pnl": _amount(net) if known else None,
                "fees": _amount(fees) if complete else None, "known_fees": _amount(fees) if known else None,
                "net_sample_count": len(known), "fees_complete": complete,
                "wins": sum(value > 0 for value in net_values) if known else None,
                "losses": sum(value < 0 for value in net_values) if known else None,
                "breakeven": sum(value == 0 for value in net_values) if known else None,
                "gross_wins": sum(value > 0 for value in gross_values),
                "gross_losses": sum(value < 0 for value in gross_values),
                "cost_bases": sorted({row["cost_basis"] for row in rows}),
                "includes_simulated_fees": any("simulation" in row["cost_basis"] for row in known)}

    @staticmethod
    def _example(row):
        return {key: row[key] for key in ("match_id", "source", "symbol", "market", "quantity",
                "entry_price", "exit_price", "gross_pnl", "fees", "net_pnl", "cost_basis", "closed_at")} | {
                    "fee_allocation_complete": bool(row["fee_complete"]),
                    "context": _prompt_value(json.loads(row["context"]))}

    @staticmethod
    def _relevance(row, symbol, features):
        score = 10 if symbol and row["symbol"] == symbol else 0
        context = json.loads(row["context"])
        observed = context.get("features") or context.get("entry", {}).get("features") or {}
        if not observed:
            observed = context.get("entry", {}).get("decision", {}).get("features", {})
        if isinstance(features, dict) and isinstance(observed, dict):
            for key, value in features.items():
                if key not in observed:
                    continue
                if observed[key] == value:
                    score += 1
                    continue
                try:
                    target, actual = _number(value), _number(observed[key])
                    score += float(1 / (1 + abs(target - actual) / max(Decimal(1), abs(target))))
                except (ValueError, ArithmeticError):
                    pass
        return score

    def summary(self, market=None, symbol=None, features=None):
        """Return observed evidence and relevant examples, never a trade veto.

        Ledger and fill-derived outcomes are reported separately. For a symbol,
        ledger matches are authoritative through their latest matched exit;
        newer FIFO outcomes stay visible with unknown fees. Older unmatched
        coverage is disclosed separately, never double-counted as new trades.
        """
        requested_market = _market(market) if market else None
        requested_symbol = _symbol(symbol, requested_market) if symbol else None
        with self._db() as db:
            db.execute("BEGIN")
            rows = [dict(row) for row in db.execute("SELECT * FROM outcomes ORDER BY closed_at,rowid")]
            fills = [dict(row) for row in db.execute("SELECT * FROM fills")]
            decisions = db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0]
        if requested_market:
            rows = [row for row in rows if row["market"] == requested_market]
            fills = [row for row in fills if row["market"] == requested_market]
        ledger = [row for row in rows if row["source"] == "authoritative_ledger"]
        derived = [row for row in rows if row["source"] == "broker_fill_fifo"]
        covered_through = {}
        for row in ledger:
            key = (row["market"], row["symbol"])
            covered_through[key] = max(covered_through.get(key, ""), row["closed_at"])
        newer_derived = [row for row in derived if row["closed_at"] > covered_through.get(
            (row["market"], row["symbol"]), "")]
        selected = ledger + newer_derived
        covered_derived = [row for row in derived if row not in newer_derived]
        ranked = sorted(selected, key=lambda row: (
            self._relevance(row, requested_symbol, features), row["closed_at"], row["outcome_key"]), reverse=True)
        # Best/worst use net evidence when fees are known; gross examples are
        # explicitly separate instead of silently mixing the two measures.
        known_net = [row for row in selected if row["net_pnl"] is not None and row["fee_complete"]]
        best = max(known_net, key=lambda row: _number(row["net_pnl"]), default=None)
        worst = min(known_net, key=lambda row: _number(row["net_pnl"]), default=None)
        gross_best = max(selected, key=lambda row: _number(row["gross_pnl"]), default=None)
        gross_worst = min(selected, key=lambda row: _number(row["gross_pnl"]), default=None)
        totals = self._totals(selected)
        totals.update({"schema_version": 1, "mode": "paper", "execution_gate": False,
            "market": requested_market, "requested_symbol": requested_symbol,
            "confirmed_fill_count": len(fills), "decision_count": decisions,
            "unmatched_sell_quantity": _amount(sum((_number(row["unmatched_quantity"]) for row in fills), Decimal(0))),
            "ledger_outcomes": self._totals(ledger), "fill_derived_gross_outcomes": self._totals(derived),
            "source_policy": "ledger_through_latest_matched_exit_plus_newer_verified_fill_fifo",
            "ledger_covered_through": [{"market": key[0], "symbol": key[1], "through": value}
                                       for key, value in sorted(covered_through.items())],
            "newer_fill_derived_outcomes": self._totals(newer_derived),
            "covered_fill_derived_outcomes": self._totals(covered_derived),
            "best": self._example(best) if best else None, "worst": self._example(worst) if worst else None,
            "gross_best": self._example(gross_best) if gross_best else None,
            "gross_worst": self._example(gross_worst) if gross_worst else None,
            "examples": [self._example(row) for row in ranked[:PROMPT_EXAMPLES]],
            "examples_limit": PROMPT_EXAMPLES,
            "symbol_outcomes": self._totals([row for row in selected if row["symbol"] == requested_symbol])
                if requested_symbol else None,
            "limitations": ["Past paper outcomes do not guarantee future returns.",
                "Gross P&L excludes unknown fees; net P&L requires verified fee allocation.",
                "Unmatched sells have no invented opening cost basis.",
                "Earlier fill-derived outcomes for a ledger-covered symbol are reported separately to avoid duplicate P&L."]})
        return totals
