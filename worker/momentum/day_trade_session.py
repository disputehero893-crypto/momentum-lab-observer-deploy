"""Separate day-trade equity session for ``small_cap_candle_patterns_iex_v1`` (PAPER ONLY).

Runs inside ``serve-paper`` next to the large-cap watchlist session and the
crypto loop, on the same paper client, journal, kill switch and session ledger,
but with its own scope (the way #65 segregates crypto):

* Symbols: only symbols OUTSIDE the large-cap ``WATCHLIST`` and never crypto.
* Orders: its own journal event types (``day_trade_order_*``), so the large-cap
  session never counts these orders or positions as its own, and this session
  only reconciles positions/orders for its own symbols.
* Data: ``build_provider_set`` (FMP float, Alpaca movers + news) and IEX 1-minute
  bars from the same paper client. Missing providers or keys block ONLY this
  session (reported in ``blockers``); they are not in ``Config.paper_blockers()``.
* Risk: the engine's caps (clamped to RiskConfig: $25/trade, $75/day, $1,000
  notional, one position) plus the #8 ``check_paper_intent`` screen on every
  entry with account-wide stock exposure and the shared realized-P&L ledger.
  Protective exits are not screened.
* Paper host only: everything goes through ``PaperClient`` (paper-api only).
"""
from __future__ import annotations

import os
import sqlite3
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any, Callable

from .activities import crypto_paper_pair
from .alpaca import PaperDisabled, parse_time, quote_feed_age, standing_quote_tolerance
from .day_trade_core import DTBar, REGULAR_CLOSE, REGULAR_OPEN, SessionClock, cents_down, cost_allowance
from .execution_safety import STOCK_DAILY_LOSS_CUTOFF, stock_daily_loss_cutoff_hit
from .ledger import paper_session_ledger_valid
from .models import NY, Decision, plain
from .small_cap_candle_patterns_iex_v1 import PROFILE_ID, CandleIexV1Params, SmallCapCandlePatternsIexV1
from . import stock_quote_fallback

EVENT_PREFIX = "day_trade"
REQUESTED = EVENT_PREFIX + "_order_requested"
TERMINAL = {"filled", "canceled", "expired", "rejected", "replaced"}
MAX_SYMBOLS = 9                    # one bounded bar request per cycle (API max 10)
MOVERS_MAX_EVAL = 27               # market_movers: top-ranked movers get bars (3 bounded requests)
MOVERS_ASSET_CHECKS_PER_SCAN = 40  # new tradability lookups per scan (cached for the day)
MOVERS_MAX_SCAN_ROWS = 200
SCAN_INTERVAL_SECONDS = 60.0
CANDLE_JOURNAL_RUN = "paper-candles"
CANDLE_JOURNAL_EVENT = "paper_candle_decisions"
# An entry refreshes the session ledger first when its watermark would expire
# within this many seconds (ledger.PAPER_SESSION_LEDGER_MAX_AGE_SECONDS = 15),
# leaving room for the quote read, the paper screen and the submit guards.
LEDGER_SUBMIT_HEADROOM_SECONDS = 5
_SUBMISSION_REFUSALS = {
    "after_entry_cutoff": "after_entry_cutoff",
    "complete_current_session_pnl_and_fee_ledger_missing": "session_ledger_stale_before_submit",
    "Quote stale before order submission": "quote_stale_before_submit",
    "Intention stale before order submission": "intent_stale_before_submit",
    "A fresh paper risk approval is required": "risk_approval_stale_before_submit",
    "Paper equity slot is already occupied": "equity_slot_occupied",
    "An earlier paper equity buy is unresolved": "prior_equity_buy_unresolved",
    "New entries are durably halted": "new_entries_halted",
    "Paper execution configuration is not approved": "paper_configuration_unapproved",
    "no_quote_for_entry": "no_quote_for_entry",
    "no_quote_for_exit": "no_quote_for_exit",
}


def _whole(value) -> int:
    number = Decimal(str(value))
    if not number.is_finite() or number != number.to_integral_value():
        raise ValueError("whole-share quantity required")
    return int(number)


def is_crypto_row(row: dict) -> bool:
    symbol = row.get("symbol")
    return (row.get("asset_class") == "crypto" or crypto_paper_pair(symbol, asset_class=row.get("asset_class")) is not None
            or (isinstance(symbol, str) and "/" in symbol))


@dataclass(frozen=True)
class DayTradeScope:
    profile: str
    config_id: str
    excluded_symbols: frozenset
    event_prefix: str = EVENT_PREFIX
    # WATCHLIST symbols both sessions may trade (DAY_TRADE_EXCLUDED_SYMBOLS set).
    shared_symbols: frozenset = frozenset()

    def allows(self, symbol: str) -> bool:
        return (isinstance(symbol, str) and symbol not in self.excluded_symbols
                and crypto_paper_pair(symbol) is None and "/" not in symbol)


def latest_equity_buyer(journal, symbol: str) -> str | None:
    """"paper" or "day_trade": the session whose buy request for ``symbol`` is newest.

    Used only for shared symbols. The account-wide equity slot allows no new
    buy while any equity position or open buy exists, so an open position in a
    shared symbol always comes from the newest buy request for it.
    """
    best, owner = -1, None
    for prefix in ("paper", EVENT_PREFIX):
        try:
            events = journal.events(event_type=prefix + "_order_requested")
        except Exception:
            continue
        for event in events:
            intent = (event.get("payload") or {}).get("intent") or {}
            if intent.get("side") == "buy" and intent.get("symbol") == symbol:
                seq = int(event.get("seq") or 0)
                if seq > best:
                    best, owner = seq, prefix
    return owner


def day_trade_claims(journal) -> tuple[frozenset, frozenset]:
    """(client_order_ids, symbols) owned by the day-trade session, from the journal."""
    ids, symbols = set(), set()
    try:
        events = journal.events(event_type=REQUESTED)
    except Exception:
        return frozenset(), frozenset()
    for event in events:
        payload = event.get("payload") or {}
        if payload.get("client_order_id"):
            ids.add(str(payload["client_order_id"]))
        symbol = (payload.get("intent") or {}).get("symbol")
        if symbol:
            symbols.add(str(symbol))
    return frozenset(ids), frozenset(symbols)


def foreign_filter(watchlist, claims: tuple[frozenset, frozenset], shared=frozenset(), owner=None):
    """Predicates for the large-cap session: rows owned by crypto or the day-trade session.

    ``shared`` symbols (empty by default) are owned per position by the newest
    equity buyer (``owner(symbol)``) and per order by client_order_id.
    """
    ids, symbols = claims
    watch = set(watchlist)
    shared = frozenset(shared)

    def position(row):
        symbol = row.get("symbol")
        if symbol in shared:
            return not is_crypto_row(row) and owner is not None and owner(symbol) == EVENT_PREFIX
        return is_crypto_row(row) or (symbol in symbols and symbol not in watch)

    def order(row):
        symbol = row.get("symbol")
        if symbol in shared:
            return str(row.get("client_order_id")) in ids
        return is_crypto_row(row) or (str(row.get("client_order_id")) in ids and symbol not in watch)
    return position, order



# Fields we may keep from a scan_log row. Headlines, news text and raw provider
# payloads stay out of paper_events (tickers, score, reasons, timestamp only).
_SCAN_SCORE_KEYS = ("rank", "iex_pace_rvol", "iex_rvol_raw", "float_shares", "float_evidence", "fresh_catalyst",
                    "pct_change", "last", "sources", "tradable")
_MAX_SCAN_ROWS = 50


def scanner_picks_payload(scan_log, *, scanned_at, profile, watch_policy=None) -> dict:
    """Compact, non-secret record of one scanner pass, safe for paper_events.

    ``market_movers`` keeps up to 200 rows in scanner rank order; the legacy
    policy keeps the first 50 symbols alphabetically, as before.
    """
    picks = []
    items = sorted((scan_log or {}).items())
    limit = _MAX_SCAN_ROWS
    if watch_policy == "market_movers":
        items = sorted(items, key=lambda item: ((item[1] or {}).get("rank") or 10_000, item[0]))
        limit = MOVERS_MAX_SCAN_ROWS
    for symbol, row in items[:limit]:
        row = row or {}
        item = {
            "symbol": str(symbol),
            "passed": bool(row.get("passed")),
            "reasons": [str(reason) for reason in (row.get("reasons") or [])][:16],
        }
        for key in _SCAN_SCORE_KEYS:
            if key not in row or row[key] is None:
                continue
            value = row[key]
            if key == "fresh_catalyst":
                item[key] = bool(value)
            elif key == "sources":
                item[key] = [str(source) for source in value][:4] if isinstance(value, (list, tuple)) else []
            elif isinstance(value, bool):
                item[key] = value
            elif isinstance(value, int) and not isinstance(value, bool):
                item[key] = value
            else:
                item[key] = format(value, "f") if isinstance(value, Decimal) else str(value)
        picks.append(item)
    if hasattr(scanned_at, "isoformat"):
        stamp = scanned_at.isoformat()
    else:
        stamp = str(scanned_at)
    payload = {
        "profile": profile,
        "scanned_at": stamp,
        "scanned_symbols": len(picks),
        "candidates": [row["symbol"] for row in picks if row["passed"]],
        "picks": picks,
        "mode": "paper",
    }
    if watch_policy is not None:
        payload["watch_policy"] = watch_policy
        payload["total_scanned"] = len(scan_log or {})
    return payload


class DayTradeEquitySession:
    def __init__(self, config, provider, journal, *, providers=None, engine=None, clock=None,
                 execution_guard: Callable[[], bool] | None = None, env=None, advisor=None):
        from .day_trade_data import build_provider_set
        from .risk import RiskConfig
        self.config = config
        self.provider = provider
        self.journal = journal
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.execution_guard = execution_guard or (lambda: True)
        self.advisor = advisor
        self.profile = config.day_trade_profile
        self.exploration = getattr(config, "paper_exploration_enabled", False)
        self.watch_policy = getattr(config, "day_trade_watch_policy", "small_cap_gates")
        self.params = CandleIexV1Params(
            paper_exploration_enabled=self.exploration, watch_policy=self.watch_policy,
            opening_range_guard=bool(getattr(config, "day_trade_opening_range_guard_enabled", False)))
        self.risk_config = RiskConfig(**config.risk_overrides)
        self.providers = providers if providers is not None else build_provider_set(
            os.environ if env is None else env, float_facts=config.day_trade_float_facts,
            float_mode=config.day_trade_float_mode, sec_user_agent=config.sec_edgar_user_agent,
            watch_policy=self.watch_policy)
        self.engine = engine or SmallCapCandlePatternsIexV1(self.risk_config, self.providers,
                                                            data_feed=config.data_feed, params=self.params)
        excluded = getattr(config, "day_trade_scope_excluded", None)
        self.scope = DayTradeScope(PROFILE_ID, self.params.config_id,
                                   frozenset(config.watchlist) if excluded is None else excluded,
                                   shared_symbols=frozenset(getattr(config, "shared_stock_symbols", frozenset())))
        self.blockers = [] if self.profile == PROFILE_ID else ["day_trade_profile_not_selected"]
        self.blockers += list(self.engine.blockers)
        self._day = None
        self._trading_day: bool | None = None
        self._last_calendar_attempt = None
        self._applied: dict[str, int] = {}
        self._last_scan = None
        self._pending_scan_event: dict | None = None
        self._last_bar: dict[str, datetime] = {}
        self._loaded: set[str] = set()
        self._tradable: dict[str, bool] = {}
        self._last_raw_snapshot: dict[str, dict] = {}
        self.last_evidence: dict | None = None
        self.last_status: dict = {"profile": self.profile, "active": False, "blockers": list(self.blockers)}

    # ---- helpers -----------------------------------------------------------------
    def status(self) -> dict:
        return plain(self.last_status)

    def scan_summary(self) -> dict:
        """Why the scanner did or did not find candidates: counts and codes only.

        No prices, symbols or provider payloads, so it is safe for /health.
        """
        eng = self.engine
        scan_log = getattr(eng, "scan_log", {}) or {}
        reasons: dict[str, int] = {}
        for row in scan_log.values():
            for reason in (row or {}).get("reasons") or []:
                reasons[str(reason)] = reasons.get(str(reason), 0) + 1
        scanner = getattr(getattr(eng, "providers", None), "gainers_scanner", None)
        scanner_status = {}
        if scanner is not None and callable(getattr(scanner, "status", None)):
            try:
                raw = scanner.status()
                scanner_status = {"last_skip": raw.get("last_skip"), "last_error": raw.get("last_error")}
            except Exception:
                scanner_status = {"last_skip": None, "last_error": "status_unavailable"}
        float_provider = getattr(getattr(eng, "providers", None), "float_provider", None)
        float_status = {}
        if callable(getattr(float_provider, "status", None)):
            try:
                raw = float_provider.status()
                float_status = {key: raw[key] for key in (
                    "provider", "configured_symbols", "fallback_configured", "last_skip", "last_error",
                    "skip_reasons") if key in raw}
            except Exception:
                float_status = {"last_error": "status_unavailable"}
        return plain({"watch_policy": getattr(self, "watch_policy", "small_cap_gates"),
                      "last_scan_at": self._last_scan.isoformat() if self._last_scan else None,
                      "scanned_symbols": len(scan_log),
                      "candidates": len(getattr(eng, "candidates", {}) or {}),
                      "gate_rejections": dict(sorted(reasons.items(), key=lambda item: (-item[1], item[0]))[:8]),
                      "scanner": scanner_status, "float_provider": float_status})

    def take_scan_event(self) -> dict | None:
        """One-shot scanner snapshot for paper_events. Never part of /health."""
        event = self._pending_scan_event
        self._pending_scan_event = None
        return event

    def exposure(self) -> tuple[Decimal, int]:
        """Exposure and open positions owned by this session (for the large-cap screen)."""
        ev = self.last_evidence or {}
        exposure, count = Decimal("0"), 0
        for pos in (ev.get("owned") or {}).values():
            if pos["qty"] > 0:
                count += 1
                exposure += pos["qty"] * Decimal(str(pos["entry_price"]))
        for order in ev.get("open_own") or []:
            if order.get("side") == "buy":
                remaining = _whole(order.get("qty") or 0) - _whole(order.get("filled_qty") or 0)
                exposure += max(remaining, 0) * Decimal(str(order.get("limit_price") or "0"))
        return exposure, count

    def _run_id(self, day) -> str:
        return "day-trade-" + day.isoformat()

    def _start_day(self, day) -> None:
        self.engine.start_session(day)
        self.engine.positions, self.engine.pending = {}, {}
        self._day, self._applied, self._last_scan, self._pending_scan_event = day, {}, None, None
        self._last_bar, self._loaded = {}, set()
        self._last_entry_price = {}
        self._tradable = {}
        self._trading_day = False if day.weekday() >= 5 else None
        self._last_calendar_attempt = None

    def _check_calendar(self, now) -> None:
        if self._trading_day is not None or (self._last_calendar_attempt is not None
                and (now - self._last_calendar_attempt).total_seconds() < SCAN_INTERVAL_SECONDS):
            return
        self._last_calendar_attempt = now
        day = self._day.isoformat()
        try:
            rows = self.provider.calendar(day, day)
            if rows == []:
                self._trading_day = False
                return
            if not isinstance(rows, list) or len(rows) != 1 or rows[0]["date"] != day:
                return
            opened = time.fromisoformat(rows[0]["open"])
            close = time.fromisoformat(rows[0]["close"])
            if opened != REGULAR_OPEN or not opened < close <= REGULAR_CLOSE:
                return
        except (RuntimeError, ValueError, TypeError, KeyError, OSError):
            return
        self.engine.clock = SessionClock.for_day(self._day, close, paper_exploration_enabled=self.exploration)
        self._trading_day = True

    # ---- reconcile (own scope only) ----------------------------------------------
    def _reconcile(self, now) -> dict:
        errors = []
        requests = self.journal.events(event_type=REQUESTED)
        known = {}
        for event in requests:
            payload = event.get("payload") or {}
            if payload.get("client_order_id"):
                known[payload["client_order_id"]] = {**payload, "run_id": event.get("run_id")}
        orders = {}
        for client_id, request in known.items():
            order = self.provider.order_by_client_id(client_id)
            if order is None:
                gone = (self.journal.event_by_key(EVENT_PREFIX + "_order_rejected:" + client_id)
                        or self.journal.event_by_key("not-sent:" + client_id))
                if not gone:
                    errors.append("day_trade_unresolved_order_submission")
                continue
            if order.get("symbol") != request["intent"]["symbol"] or order.get("side") != request["intent"]["side"]:
                errors.append("day_trade_order_identity_mismatch")
                continue
            if order.get("filled_qty") in (None, ""):
                errors.append("day_trade_filled_quantity_unknown")
                continue
            orders[client_id] = order
        owned: dict[str, dict] = {}
        fills = []
        for client_id, request in known.items():
            order = orders.get(client_id)
            if not order:
                continue
            filled = _whole(order["filled_qty"])
            if not filled:
                continue
            symbol, side = order["symbol"], order["side"]
            price = Decimal(str(order.get("filled_avg_price") or "0"))
            if price <= 0:
                errors.append("day_trade_filled_price_unknown")
                continue
            pos = owned.setdefault(symbol, {"qty": 0, "entry_price": Decimal("0"),
                                            "setup_id": request["intent"].get("setup_id")})
            if side == "buy":
                cost = pos["entry_price"] * pos["qty"] + price * filled
                pos["qty"] += filled
                pos["entry_price"] = cost / pos["qty"]
                pos["setup_id"] = request["intent"].get("setup_id")
            elif filled > pos["qty"]:
                errors.append("day_trade_excess_sell_fill")
            else:
                pos["qty"] -= filled
            fills.append((client_id, request, order, filled, price))
        owned = {s: p for s, p in owned.items() if p["qty"] > 0}
        actual = {}
        for row in self.provider.positions():
            if is_crypto_row(row) or not self.scope.allows(row.get("symbol")):
                continue  # crypto loop or large-cap watchlist: not ours to reconcile
            if (row.get("symbol") in self.scope.shared_symbols
                    and latest_equity_buyer(self.journal, row.get("symbol")) != EVENT_PREFIX):
                continue  # shared symbol held by the large-cap sleeve
            if row.get("side") != "long":
                errors.append("day_trade_short_or_unknown_position")
                continue
            qty = _whole(row.get("qty") or 0)
            if qty:
                actual[row["symbol"]] = qty
        if {s: p["qty"] for s, p in owned.items()} != actual:
            errors.append("day_trade_position_mismatch_or_unowned_position")
        open_rows = self.provider.open_orders()
        open_own, all_equity_open = [], []
        for row in open_rows:
            if is_crypto_row(row):
                continue
            all_equity_open.append(row)
            if not self.scope.allows(row.get("symbol")):
                continue
            if row.get("client_order_id") in known:
                open_own.append(row)
            elif row.get("symbol") in self.scope.shared_symbols:
                continue  # shared symbol: the large-cap sleeve reconciles its own orders
            else:
                errors.append("day_trade_unowned_open_order")
        return {"known": known, "orders": orders, "owned": owned, "fills": fills, "open_own": open_own,
                "all_equity_open": all_equity_open, "errors": sorted(set(errors)), "as_of": now}

    def _exit_fill_detail(self, symbol, qty, price) -> dict:
        """Telemetry only: actual fill price, entry and MFE/MAE for an exit fill log."""
        detail = {"fill_price": str(price)}
        try:
            summary_fn = getattr(self.engine, "excursion_summary", None)
            tracker = getattr(self.engine, "excursions", None)
            row = tracker.get(symbol) if tracker is not None else None
            if summary_fn is not None and row is not None:
                pos = (getattr(self.engine, "positions", {}) or {}).get(symbol)
                entry = pos["entry"] if pos else getattr(self, "_last_entry_price", {}).get(symbol)
                if entry is not None:
                    detail["entry_price"] = str(entry)
                    detail.update(summary_fn(symbol, entry, qty, exit_price=price))
        except Exception:
            pass
        return detail

    def _apply_fills(self, evidence) -> None:
        """Feed broker-confirmed fill increments of today's orders into the engine (idempotent)."""
        day_run = self._run_id(self._day)
        eng = self.engine
        for client_id, request, order, filled, price in evidence["fills"]:
            if request.get("run_id") != day_run:
                continue
            done = self._applied.get(client_id, 0)
            step = filled - done
            if step <= 0:
                continue
            intent = request["intent"]
            sym = intent["symbol"]
            at = parse_time(order.get("filled_at") or order.get("updated_at") or self.clock().isoformat())
            if order["side"] == "buy":
                if sym in eng.positions:
                    pos = eng.positions[sym]
                    pos["entry"] = (pos["entry"] * pos["qty"] + price * step) / (pos["qty"] + step)
                    pos["qty"] += step
                    pos["initial_qty"] += step
                else:
                    eng.pending.setdefault(sym, {"stop": Decimal(str(intent["stop_price"])),
                                                 "entry": Decimal(str(intent["entry_limit"])),
                                                 "qty": int(intent["qty"]), "kind": intent.get("pattern", "unknown"),
                                                 "expires_at": at})
                    eng.on_entry_filled(sym, step, price, at)
            elif sym in eng.positions:
                self.__dict__.setdefault("_last_entry_price", {})[sym] = eng.positions[sym]["entry"]
                eng.on_exit_filled(sym, step, price, at)
            self._applied[client_id] = filled
        # An entry order that ended without filling frees the engine slot.
        for client_id, request in evidence["known"].items():
            order = evidence["orders"].get(client_id)
            sym = request["intent"]["symbol"]
            if order and order["side"] == "buy" and order.get("status") in TERMINAL and sym in eng.pending:
                eng.pending.pop(sym, None)

    # ---- market data -------------------------------------------------------------
    def _quote(self, symbol) -> dict | None:
        raw = (self.provider.snapshots([symbol]) or {}).get(symbol) or {}
        # Kept only so the observe-only quote fallback can reuse latestTrade from
        # this same response (no extra API call). Never read by risk or orders.
        self._last_raw_snapshot[symbol] = raw if isinstance(raw, dict) else {}
        q = raw.get("latestQuote") or {}
        if "bp" not in q or "ap" not in q:
            return None
        stamp = self.clock().isoformat().replace("+00:00", "Z")
        return {"symbol": symbol, "bid": str(q["bp"]), "ask": str(q["ap"]), "timestamp": q.get("t"),
                "received_at": stamp, "feed": self.config.data_feed}

    def _check_tradable(self) -> None:
        """market_movers: any active, tradable Alpaca US equity qualifies.

        GET /v2/assets/{symbol} (paper host), cached for the day, at most
        ``MOVERS_ASSET_CHECKS_PER_SCAN`` new lookups per scan in rank order.
        A lookup failure is "unknown" and never excludes a symbol; only an
        explicit inactive / not-tradable / non-us_equity answer does.
        """
        lookup = getattr(self.provider, "stock_asset", None)
        candidates = getattr(self.engine, "candidates", {}) or {}
        scan_log = getattr(self.engine, "scan_log", {}) or {}
        ranked = sorted(candidates, key=lambda symbol: (getattr(candidates[symbol], "rank", None) or 10_000, symbol))
        budget = MOVERS_ASSET_CHECKS_PER_SCAN
        for symbol in ranked:
            if symbol not in self._tradable and callable(lookup) and budget > 0:
                budget -= 1
                try:
                    asset = lookup(symbol)
                    if isinstance(asset, dict):
                        self._tradable[symbol] = bool(asset.get("tradable") is True and asset.get("status") == "active"
                                                      and asset.get("class", "us_equity") == "us_equity")
                except Exception:
                    pass  # unknown: keep watching; the broker still validates any order
            known = self._tradable.get(symbol)
            row = scan_log.get(symbol)
            if isinstance(row, dict):
                row["tradable"] = known
            if known is False:
                candidates.pop(symbol, None)
                if isinstance(row, dict):
                    row["passed"] = False
                    row["reasons"] = list(row.get("reasons") or []) + ["not_tradable_on_alpaca"]

    def _bars(self, symbols, now) -> list[DTBar]:
        if not symbols:
            return []
        minute = now.replace(second=0, microsecond=0)
        out = []
        new = [s for s in symbols if s not in self._loaded]
        open_utc = datetime.combine(self._day, time(9, 30), NY).astimezone(timezone.utc)
        for symbol in new:
            rows = self.provider.bars(symbol, open_utc.isoformat(), (minute - timedelta(microseconds=1)).isoformat())
            received = self.clock()
            out.extend(DTBar.from_mapping(symbol, {**r, "received_at": received}) for r in rows or [])
            self._loaded.add(symbol)
        recent = [s for s in symbols if s not in new]
        if recent:
            page = self.provider.observation_bars(recent, timeframe="1Min", start=minute - timedelta(minutes=9),
                                                  end=minute - timedelta(microseconds=1))
            if not isinstance(page, dict) or page.get("next_page_token"):
                raise ValueError("Incomplete recent bars")
            received = self.clock()
            for symbol, rows in ((page or {}).get("bars") or {}).items():
                if symbol in recent:
                    out.extend(DTBar.from_mapping(symbol, {**r, "received_at": received}) for r in rows or [])
        fresh = []
        for bar in sorted(out, key=lambda b: (b.symbol, b.start)):
            if bar.end > now or bar.start <= self._last_bar.get(bar.symbol, datetime.min.replace(tzinfo=timezone.utc)):
                continue
            self._last_bar[bar.symbol] = bar.start
            fresh.append(bar)
        return fresh

    def _journal_candle_decisions(self, observed, actions, entry_blockers):
        """Write one bounded batch so Supabase delivery can resume after a restart."""
        if not observed:
            return True
        rows = []
        for bar, decision in observed:
            intent = decision.intent or {}
            action = actions.get(id(decision)) or {}
            metrics = decision.metrics
            rows.append({
                "symbol": bar.symbol,
                "timeframe": metrics.get("timeframe", intent.get("timeframe", "1m")),
                "bar_start": metrics.get("bar_start", bar.start.isoformat()),
                "bar_end": metrics.get("bar_end", bar.end.isoformat()),
                "received_at": metrics.get("bar_received_at", bar.received_at.isoformat() if bar.received_at else None),
                "accepted": decision.accepted, "reasons": list(decision.reasons),
                "pattern_reasons": metrics.get("reasons") if decision.reasons[:1] == ("no_pattern",) else None,
                "side": intent.get("side"), "pattern": intent.get("pattern"),
                "submitted": action.get("submitted") is True,
                "risk_reason": action.get("paper_intent_reason"),
                "outcome": ("submitted" if action.get("submitted") else action.get("skipped") or
                            action.get("error_code") or ("no_submission" if decision.accepted else "rejected")),
                "entry_blockers": entry_blockers if intent.get("side") == "buy" else [],
            })
        # Paper order submission is independent of cloud telemetry delivery.
        # Preserve the disk reserve used by other observation writes.
        batch_id = uuid.uuid4().hex
        return self.journal.append_sampled(CANDLE_JOURNAL_RUN, CANDLE_JOURNAL_EVENT,
            plain({"profile": self.profile, "decisions": rows}), key="candle-batch:" + batch_id,
            timestamp=self.clock().isoformat(), signature=batch_id) is not None

    # ---- risk screen -------------------------------------------------------------
    def _screen(self, intent, quote, evidence, ledger) -> tuple[bool, str]:
        from .alpaca import PaperClient
        from .paper_risk import PaperIntent, RiskState, check_paper_intent, limits_for_risk
        try:
            exposure, count = Decimal("0"), 0
            for row in self.provider.positions():
                if is_crypto_row(row):
                    continue
                qty = _whole(row.get("qty") or 0)
                if qty > 0:
                    count += 1
                    exposure += qty * Decimal(str(row.get("avg_entry_price") or "0"))
            for row in evidence["all_equity_open"]:
                if row.get("side") == "buy":
                    remaining = _whole(row.get("qty") or 0) - _whole(row.get("filled_qty") or 0)
                    exposure += max(remaining, 0) * Decimal(str(row.get("limit_price") or "0"))
            seen = set()
            for kind in ("paper_order_requested", REQUESTED):
                for event in self.journal.events(event_type=kind):
                    cid = (event.get("payload") or {}).get("client_order_id")
                    if cid:
                        seen.add(str(cid))
            now = self.clock()
            age = quote_feed_age(quote, now, standing_tolerance=standing_quote_tolerance(self.config))
            net_pnl = Decimal(str(ledger["realized_pnl"])) - Decimal(str(ledger["fees"]))
            state = RiskState(exposure=exposure, realized_daily_pnl=net_pnl,
                              open_positions=count, feed_age_ms=int(age * 1000) if age >= 0 else -1,
                              kill_switch=self.journal.kill_switch().get("enabled") is not False,
                              seen_order_ids=frozenset(seen))
            qty, price = _whole(intent["qty"]), Decimal(str(intent["entry_limit"]))
            approved, reason = check_paper_intent(
                PaperIntent(intent["symbol"], Decimal(qty), price, PaperClient.client_order_id(intent)),
                state, limits_for_risk(self.risk_config, feed=self.config.data_feed))
            if not approved:
                return approved, reason
            stop = Decimal(str(intent["stop_price"]))
            if not stop.is_finite() or not 0 < stop < price:
                return False, "paper_intent_screen_failed"
            caps = self.engine.caps
            planned_loss = qty * (price - stop + cost_allowance(price, caps.cost_floor))
            if planned_loss > caps.per_trade_risk:
                return False, "per_trade_risk_exceeded"
            if planned_loss > caps.daily_loss + net_pnl:
                return False, "daily_loss_remaining_insufficient"
            return approved, reason
        except Exception:
            return False, "paper_intent_screen_failed"

    # ---- cycle -------------------------------------------------------------------
    def _note_candidate(self, intent, *, submitted, outcome):
        if not self.exploration or self.advisor is None:
            return
        try:
            self.advisor.note_candidate(
                intent.get("source", "rules"), intent, self.advisor.signal(intent.get("symbol")),
                submitted=submitted, outcome=outcome)
        except Exception:
            pass

    def _learning_feedback(self, evidence, ledger, ledger_ok):
        ai = self.advisor
        if ai is None or evidence.get("errors"):
            return
        records = []
        for cid, request, order, qty, price in evidence.get("fills", []):
            if qty <= 0:
                continue
            intent = request.get("intent") or {}
            records.append({**order, "broker_order_id": order.get("id"),
                            "client_order_id": cid, "asset_class": "us_equity",
                            "filled_qty": str(qty), "filled_avg_price": str(price),
                            "intent": intent,
                            "setup_id": intent.get("setup_id"),
                            "decision_id": intent.get("decision_id", intent.get("setup_id")),
                            "source": intent.get("source", "rules")})
        try:
            ai.record_confirmed_fills(records)
            if ledger_ok:
                ai.record_accounting_snapshot(ledger)
        except Exception:
            pass  # A feedback transport failure cannot invalidate broker fills.

    def _ai_decisions(self, now, decisions, observed):
        """Let the shared Gemini advisor contribute to the scanner-owned stocks."""
        ai = self.advisor
        if not self.exploration or ai is None or not getattr(ai, "enabled", False):
            return decisions
        from .candle_patterns import PatternSignal
        items, contexts = [], {}
        symbols = sorted(set(self.engine.candidates) | set(self.engine.positions))
        for symbol in symbols:
            series = self.engine.series.get((symbol, "1m"))
            if series is None or not series.bars:
                continue
            quote = self._quote(symbol)
            if quote is None:
                continue
            bars = [plain({"start": b.start, "open": b.open, "high": b.high,
                           "low": b.low, "close": b.close, "volume": b.volume})
                    for b in series.bars]
            items.append((symbol, bars, {"bid": quote["bid"], "ask": quote["ask"], "as_of": now.isoformat()}))
            contexts[symbol] = (series, quote)
        try:
            ai.start_reads(items)
            ai.wait()
        except Exception:
            return decisions
        for symbol, (series, quote) in contexts.items():
            try:
                signal = ai.signal(symbol)
                if signal is None or signal.status != "ok" or signal.symbol != symbol:
                    continue
                if signal.call == "sell" and symbol in self.engine.positions:
                    if not any(d.accepted and (d.intent or {}).get("symbol") == symbol
                               and (d.intent or {}).get("side") == "sell" for d in decisions):
                        decisions.append(self.engine._exit(symbol, self.engine.positions[symbol]["qty"],
                                                           "gemini_sell_signal", Decimal(quote["bid"])))
                    continue
                if signal.call != "buy":
                    continue
                existing = next((d for d in decisions if d.accepted and (d.intent or {}).get("symbol") == symbol
                                 and (d.intent or {}).get("side") == "buy"), None)
                if existing is not None:
                    tagged = replace(existing,
                        intent={**existing.intent, "source": "confluence", "ai_signal": signal.to_dict()})
                    decisions[decisions.index(existing)] = tagged
                    for index, (bar, decision) in enumerate(observed):
                        if decision is existing:
                            observed[index] = (bar, tagged)
                            break
                    continue
                if symbol in self.engine.positions or symbol in self.engine.pending:
                    continue
                bar = series.bars[-1]
                low = min(min(b.low for b in series.bars[-5:]), Decimal(quote["bid"]))
                pattern = PatternSignal("gemini_" + str(signal.pattern or "movement"), "1m", len(series) - 1,
                                        Decimal(quote["ask"]), low, (), {"ai_reason": signal.reason})
                decision = self.engine.admit(pattern, bar)
                if decision.accepted:
                    decision = replace(decision, intent={**decision.intent, "source": "ai",
                                                         "ai_signal": signal.to_dict()})
                decisions.append(decision)
                observed.append((bar, decision))
            except Exception:
                continue
        return decisions

    def _observe_quote_fallback(self, status, intent, quote, bar):
        """OBSERVE-ONLY (STOCK_QUOTE_FALLBACK_MODE=observe): log what a synthetic IEX
        quote would have done for an accepted entry whose real quote is unusable.

        The returned record is appended to ``status`` for paper_events logging only;
        the caller keeps the real quote for the screen and for submission."""
        try:
            if stock_quote_fallback.fallback_mode(self.config) != stock_quote_fallback.MODE_OBSERVE:
                return None
            if len(status.get("quote_fallback_observations") or ()) >= stock_quote_fallback.MOVERS_MAX_OBSERVATIONS:
                return None
            symbol = intent.get("symbol")
            series = (getattr(self.engine, "series", {}) or {}).get((symbol, "1m"))
            bars = list(series.bars) if series is not None and getattr(series, "bars", None) else (
                [bar] if bar is not None else [])
            record = stock_quote_fallback.observe_movers_entry(
                self.config, symbol=symbol, quote=quote,
                raw_snapshot=self._last_raw_snapshot.get(symbol),
                bars=bars, now=self.clock(), max_quote_age_seconds=self.risk_config.max_quote_age_seconds,
                entry_limit=intent.get("entry_limit"), watch_policy=self.watch_policy)
            if record is not None:
                record["pattern"] = intent.get("pattern")
                status.setdefault("quote_fallback_observations", []).append(record)
            return record
        except Exception:
            return None

    def _refreshed_ledger(self, refresh_ledger):
        """A newly imported, valid session ledger, or None. Never raises."""
        try:
            candidate = refresh_ledger()
        except Exception:
            return None
        return candidate if paper_session_ledger_valid(candidate, self.clock()) else None

    def cycle(self, *, execute: bool, session_ledger: dict | None, allow_entries: bool = True,
              refresh_ledger: Callable[[], dict | None] | None = None) -> dict:
        """refresh_ledger (optional) re-imports broker activities and returns a fresh
        session ledger. It runs only right before an armed entry whose ledger would
        go stale before submission; the submit guard still checks the ledger."""
        status = {"profile": self.profile, "active": False, "execute": bool(execute), "blockers": list(self.blockers),
                  "actions": [], "decisions": [], "exit_fills": [], "errors": [], "orders_submitted": 0}
        self.last_status = status
        if self.blockers:
            return plain(status)
        now = self.clock()
        day = now.astimezone(NY).date()
        if day != self._day:
            self._start_day(day)
        self._check_calendar(now)
        run_id = self._run_id(day)
        evidence = self._reconcile(now)
        self.last_evidence = evidence
        status["errors"] = list(evidence["errors"])
        reconciled = not evidence["errors"]
        if reconciled:
            self._apply_fills(evidence)
            if self.exploration:
                try:
                    account = self.provider.account()
                    self.engine.set_paper_account(equity=account["equity"], buying_power=account["buying_power"])
                except (RuntimeError, ValueError, TypeError, KeyError, ArithmeticError):
                    status["errors"].append("paper_account_budget_unavailable")
                    reconciled = False
            # Log a terminal order's confirmed cumulative fill once, including
            # any executed shares of an order later canceled or expired.
            status["exit_fills"] = [
                {"client_order_id": client_id, "symbol": order["symbol"], "qty": qty, "price": str(price),
                 "reason": request["intent"].get("reason"), "pattern": request["intent"].get("pattern"),
                 "filled_at": order.get("filled_at") or order.get("updated_at"), "status": order["status"],
                 **self._exit_fill_detail(order["symbol"], qty, price)}
                for client_id, request, order, qty, price in evidence["fills"]
                if order["side"] == "sell" and order["status"] in TERMINAL and order["status"] != "rejected"
            ]
        orphans = []
        for symbol, pos in evidence["owned"].items():
            if symbol not in self.engine.positions:
                status["errors"].append("day_trade_position_not_from_today")
                orphans.append(Decision(True, ("exit", "orphan_flatten"), {
                    "symbol": symbol, "side": "sell", "action": "exit", "qty": pos["qty"], "reason": "orphan_flatten",
                    "pattern": "unknown", "mode": "paper", "profile": PROFILE_ID}, profile=PROFILE_ID))
        ledger_ok = paper_session_ledger_valid(session_ledger, now)
        self._learning_feedback(evidence, session_ledger, ledger_ok)
        control = self.journal.kill_switch()
        halted = bool(control.get("enabled")) or not allow_entries
        engine_ok = self._trading_day is True and self.engine.clock.in_regular_session(now)
        if self._trading_day is None:
            status["errors"].append("day_trade_calendar_unavailable")
        decisions, observed = [], []
        if engine_ok and not self.engine.clock.must_flatten(now):
            entry_time = self.engine.clock.entries_allowed(now)
            if entry_time and (self._last_scan is None
                    or (now - self._last_scan).total_seconds() >= SCAN_INTERVAL_SECONDS):
                self._last_scan = now
                try:
                    self.engine.refresh_candidates(now)
                    if self.watch_policy == "market_movers":
                        self._check_tradable()
                    self._pending_scan_event = scanner_picks_payload(
                        getattr(self.engine, "scan_log", {}) or {},
                        scanned_at=now, profile=self.profile,
                        watch_policy=self.watch_policy if self.watch_policy != "small_cap_gates" else None)
                except Exception:
                    status["errors"].append("day_trade_scanner_failed")
            symbols = sorted(self.engine.positions)
            if entry_time:
                ranked = sorted(self.engine.candidates, key=lambda symbol: (
                    getattr(self.engine.candidates[symbol], "rank", None) or 10_000, symbol))
                symbols.extend(s for s in ranked
                               if s not in self.engine.positions and self.scope.allows(s))
            try:
                selected = (symbols if self.exploration else
                            symbols[:MOVERS_MAX_EVAL] if self.watch_policy == "market_movers" else symbols[:MAX_SYMBOLS])
                for offset in range(0, len(selected), MAX_SYMBOLS):
                    for bar in self._bars(selected[offset:offset + MAX_SYMBOLS], now):
                        evaluated = self.engine.on_bar(bar)
                        decisions.extend(evaluated)
                        observed.extend((bar, decision) for decision in evaluated)
            except Exception:
                status["errors"].append("day_trade_bars_failed")
            decisions = self._ai_decisions(now, decisions, observed)
        marks = {}
        for symbol in list(self.engine.positions):
            try:
                quote = self._quote(symbol)
                if quote:
                    marks[symbol] = Decimal(quote["bid"])
            except Exception:
                pass
        management_at = self.clock()
        force_flatten = self.engine.clock.must_flatten(management_at)
        candle_actions = {}
        if force_flatten:
            # The cutoff can arrive during a bar or quote read. Replace candle
            # exits with the full-position instructions from manage().
            candle_actions.update((id(d), {"skipped": "superseded_by_session_flatten"})
                                  for d in decisions if (d.intent or {}).get("side") == "sell")
            decisions = [d for d in decisions if (d.intent or {}).get("side") != "sell"]
        decisions.extend(self.engine.manage(management_at, marks))
        # Between 1-minute bars the stop is also watched on the live bid.
        exiting = {(d.intent or {}).get("symbol") for d in decisions if d.accepted and (d.intent or {}).get("side") == "sell"}
        for symbol, pos in self.engine.positions.items():
            if symbol not in exiting and symbol in marks and marks[symbol] <= pos["stop"]:
                decisions.append(self.engine._exit(symbol, pos["qty"],
                                                   "breakeven_stop" if pos["partial_done"] else "stop", pos["stop"]))
        decisions.extend(orphans)
        status["active"] = bool(execute and reconciled and ledger_ok and engine_ok)
        entry_blockers = [reason for blocked, reason in (
            (not execute, "stock_paper_execution_not_armed"),
            (not ledger_ok, "session_ledger_incomplete"),
            (not reconciled, "paper_position_not_reconciled"),
            (halted, "new_entries_halted"),
            (not engine_ok, "outside_regular_session"),
            (engine_ok and not self.engine.clock.entries_allowed(management_at), "after_entry_cutoff"),
        ) if blocked]
        status["entry_blockers"] = sorted(set(entry_blockers + status["errors"]))
        status["decisions"] = [plain({"accepted": d.accepted, "reasons": list(d.reasons),
                                      "symbol": (d.intent or {}).get("symbol") or d.metrics.get("symbol"),
                                      **({"pattern_reasons": d.metrics["reasons"]} if d.reasons[:1] == ("no_pattern",)
                                         and "reasons" in d.metrics else {})})
                               for d in decisions if d.accepted or d.reasons[:1] not in (("not_a_candidate",),)][-20:]
        risk_config_id = self.risk_config.config_id

        def guard(side):
            def check():
                if self.execution_guard() is not True:
                    raise PaperDisabled("Execution service is stopping")
                if self.config.paper_blockers():
                    raise PaperDisabled("Paper execution configuration is not approved")
                if side == "buy" and (self.journal.kill_switch().get("enabled") or not allow_entries):
                    raise PaperDisabled("New entries are durably halted")
                if side == "buy":
                    checked_at = self.clock()
                    if not self.engine.clock.entries_allowed(checked_at):
                        raise PaperDisabled("after_entry_cutoff")
                    if not paper_session_ledger_valid(session_ledger, checked_at):
                        raise PaperDisabled("complete_current_session_pnl_and_fee_ledger_missing")
                return True
            return check

        decision_bars = {id(decision): bar for bar, decision in observed}
        for decision in decisions:
            if not decision.accepted:
                continue
            intent = dict(decision.intent or {})
            signal_observed_at = intent.get("observed_at")  # bar-end time of the signal (telemetry)
            sym = intent.get("symbol")
            action = {"kind": None, "symbol": sym, "submitted": False, "pattern": intent.get("pattern")}
            fallback = None
            try:
                if intent.get("action") == "cancel_entry":
                    action["kind"] = "day_trade_cancel_entry"
                    for order in evidence["open_own"]:
                        if order.get("symbol") == sym and order.get("side") == "buy" and execute:
                            self.provider.cancel(order, self.journal, run_id, guard=self.execution_guard)
                            action["submitted"] = True
                elif intent.get("side") == "sell":
                    action["kind"] = "day_trade_exit"
                    if not execute or sym not in evidence["owned"]:
                        action["skipped"] = "not_executing_or_not_owned"
                    elif not reconciled:
                        action["skipped"] = "paper_position_not_reconciled"
                    elif any(o.get("symbol") == sym and o.get("side") == "sell" for o in evidence["open_own"]):
                        action["skipped"] = "exit_already_working"
                        for o in evidence["open_own"]:
                            if o.get("symbol") == sym and o.get("side") == "sell":
                                placed = parse_time(o.get("submitted_at") or self.clock().isoformat())
                                if (force_flatten and _whole(o["qty"]) - _whole(o.get("filled_qty") or 0)
                                        < evidence["owned"][sym]["qty"]):
                                    self.provider.cancel(o, self.journal, run_id, guard=self.execution_guard)
                                    action["skipped"] = "partial_exit_canceled_for_flatten"
                                elif (self.clock() - placed).total_seconds() >= self.params.limit_ttl_seconds:
                                    # Re-price next cycle at the then-current bid.
                                    self.provider.cancel(o, self.journal, run_id, guard=self.execution_guard)
                                    action["skipped"] = "stale_exit_canceled_for_reprice"
                    else:
                        quote = self._quote(sym)
                        if quote is None:
                            raise PaperDisabled("no_quote_for_exit")
                        setup = evidence["owned"][sym]["setup_id"]
                        done = sum(1 for cid, o in evidence["orders"].items() if o["side"] == "sell"
                                   and o["status"] in TERMINAL and evidence["known"][cid]["intent"].get("setup_id") == setup)
                        bid = cents_down(Decimal(quote["bid"]))
                        qty = min(int(intent["qty"]), evidence["owned"][sym]["qty"])
                        order = {"symbol": sym, "side": "sell", "mode": "paper", "profile": PROFILE_ID,
                                 "config_id": self.params.config_id, "setup_id": setup, "exit_generation": str(done),
                                 "qty": qty, "entry_limit": str(bid), "limit_price": str(bid),
                                 "observed_at": self.clock().isoformat(), "feed": self.config.data_feed,
                                 "reason": intent.get("reason"), "pattern": intent.get("pattern"), "paper_only": True,
                                 "live_enabled": False}
                        if self.exploration:
                            order["source"] = "ai" if intent.get("reason") == "gemini_sell_signal" else "rules"
                            self._note_candidate(order, submitted=False, outcome="exit_intent")
                        submitted = self.provider.submit(
                            order, self.journal, run_id, quote=quote, guard=guard("sell"), scope=self.scope)
                        action["submitted"] = True
                        self._note_candidate(order, submitted=True, outcome="exit_intent")
                        if submitted.get("status") != "rejected":
                            action["client_order_id"] = submitted.get("client_order_id")
                            action["qty"] = qty
                else:
                    action["kind"] = "day_trade_entry"
                    if (refresh_ledger is not None and execute and reconciled and not halted and not status["errors"]
                            and not paper_session_ledger_valid(
                                session_ledger, self.clock() + timedelta(seconds=LEDGER_SUBMIT_HEADROOM_SECONDS))):
                        refreshed = self._refreshed_ledger(refresh_ledger)
                        status["ledger_refreshes"] = status.get("ledger_refreshes", 0) + 1
                        if refreshed is not None:
                            # The submit guard closes over session_ledger and sees this one.
                            session_ledger, ledger_ok = refreshed, True
                        else:
                            status["ledger_refresh_failed"] = True
                    if not (execute and reconciled and ledger_ok and not halted and not status["errors"]):
                        action["skipped"] = "entries_not_armed_or_not_reconciled"
                    elif not self.scope.allows(sym):
                        action["skipped"] = "symbol_belongs_to_another_session"
                    elif stock_daily_loss_cutoff_hit(self.config, session_ledger):
                        # Execution & Safety Foundation V2: no NEW stock entries today.
                        action["skipped"] = STOCK_DAILY_LOSS_CUTOFF
                    else:
                        self._last_raw_snapshot.pop(sym, None)
                        quote = self._quote(sym)
                        fallback = self._observe_quote_fallback(status, intent, quote, decision_bars.get(id(decision)))
                        if quote is None:
                            raise PaperDisabled("no_quote_for_entry")
                        stamp = self.clock().isoformat()
                        intent.update({"observed_at": stamp, "risk_checked_at": stamp, "risk_config_id": risk_config_id,
                                       "feed": self.config.data_feed, "live_enabled": False, "paper_only": True})
                        approved, reason = self._screen(intent, quote, evidence, session_ledger)
                        action["paper_intent_reason"] = reason
                        if approved:
                            self._note_candidate(intent, submitted=False, outcome="entry_intent")
                            submitted = self.provider.submit(intent, self.journal, run_id, quote=quote, guard=guard("buy"),
                                                             scope=self.scope)
                            action["submitted"] = True
                            status["orders_submitted"] += 1
                            # Telemetry only: lets paper_run_hooks log the entry with the
                            # broker client_order_id (same idempotent key style as exits).
                            if isinstance(submitted, dict) and submitted.get("status") != "rejected":
                                action["client_order_id"] = submitted.get("client_order_id")
                                action["qty"] = intent.get("qty")
                                action["limit_price"] = intent.get("limit_price", intent.get("entry_limit"))
                                action["entry_details"] = {
                                    "stop_price": intent.get("stop_price"),
                                    "target_price": intent.get("target_price"),
                                    "pattern": intent.get("pattern"),
                                    "setup_id": intent.get("setup_id"),
                                    "strategy": intent.get("profile") or self.profile,
                                    "timeframe": intent.get("timeframe"),
                                    "signal_at": signal_observed_at,
                                    "order_observed_at": intent.get("observed_at"),
                                    "submitted_at": submitted.get("submitted_at") or submitted.get("created_at"),
                                    "fill_price": submitted.get("filled_avg_price"),
                                }
            except Exception as exc:
                action["error"] = str(exc)[:120] if isinstance(exc, PaperDisabled) else type(exc).__name__
                action["error_code"] = (_SUBMISSION_REFUSALS.get(str(exc), "submission_refused")
                                        if isinstance(exc, PaperDisabled) else "submission_failed")
            if fallback is not None:
                # Telemetry only: what the real path did with the real quote.
                fallback["real_outcome"] = (action.get("error_code") or action.get("paper_intent_reason")
                                            or action.get("skipped") or ("submitted" if action["submitted"] else None))
            if action["kind"] == "day_trade_entry" and not action["submitted"]:
                self.engine.pending.pop(sym, None)  # never hold a slot for an order that was not sent
            if action["kind"] == "day_trade_entry":
                self._note_candidate(intent, submitted=action["submitted"],
                                     outcome="entry_intent" if action["submitted"] else "entry_not_submitted")
            status["actions"].append(action)
            candle_actions[id(decision)] = action
        status["candle_decisions"] = len(observed)
        try:
            if not self._journal_candle_decisions(observed, candle_actions, status["entry_blockers"]):
                status["errors"].append("candle_decision_journal_unavailable")
        except (sqlite3.Error, OSError):
            status["errors"].append("candle_decision_journal_unavailable")
        status["errors"] = sorted(set(status["errors"]))
        status["diagnostics"] = {k: v for k, v in self.engine.diagnostics().items() if k != "scan"}
        self.last_status = status
        return plain(status)
