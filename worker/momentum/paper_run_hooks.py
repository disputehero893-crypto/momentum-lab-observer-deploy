"""Best-effort paper_runs / paper_events hooks for ObservationWorker.

Failures never raise into the observation cycle. This module never places orders.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import logging
import re
from time import monotonic

from .models import NY
from .paper_run_logging import DisabledPaperRunLogger, PaperRunLoggingError, create_paper_run_logger

LOG = logging.getLogger("momentum.paper_run_hooks")
CRYPTO_RECONCILIATION_REASONS = frozenset({
    "crypto_order_pending", "crypto_order_reconciliation_required", "crypto_order_identity_unverified",
    "crypto_order_fill_unverified", "crypto_order_position_mismatch", "crypto_order_lookup_failed",
})


def attach_logger(worker):
    """Attach a PaperRunLogger (or disabled no-op) onto an ObservationWorker."""
    try:
        worker.paper_run_logger = create_paper_run_logger(worker.config, clock=worker.clock)
    except PaperRunLoggingError as exc:
        LOG.warning("paper run logger not attached: %s", exc.code)
        worker.paper_run_logger = DisabledPaperRunLogger(reason=exc.code)


def start_session(worker, *, retry=False):
    logger = getattr(worker, "paper_run_logger", None)
    if logger is None or not logger.enabled:
        return None
    if not retry:
        worker._paper_run_started_at = worker.clock()
        worker._paper_run_recovery_pending = getattr(worker, "journal", None) is not None
    started_at = worker._paper_run_started_at
    worker._paper_run_retry_at = monotonic() + 60
    if worker._paper_run_recovery_pending:
        try:
            # The worker already owns this journal's lease. Do not close runs
            # owned by another journal, even if the same cloud owner uses both.
            instances = {event["payload"].get("instance_id") for event in
                         worker.journal.events("paper-observation", event_type="observation_started")}
            instances.discard(worker.instance_id)
            instances.discard(None)
            logger.close_interrupted_runs(instances, completed_at=started_at)
            worker._paper_run_recovery_pending = False
        except Exception as exc:
            LOG.warning("paper run recovery failed: %s", type(exc).__name__)
    if retry and logger.run_id:
        return logger.run_id
    try:
        day = started_at.astimezone(NY).date().isoformat()
        strategy = getattr(getattr(worker, "session", None), "strategy", None)
        strategy_version = getattr(strategy, "preset", None) or getattr(strategy, "profile", None) or "unknown"
        return logger.start_run(
            run_key="paper-" + day + ":" + worker.instance_id,
            strategy_version=str(strategy_version),
            watchlist=tuple(worker.config.watchlist),
            config_hash=worker.config.review_hash() if hasattr(worker.config, "review_hash") else None,
            summary={"instance_id": worker.instance_id,
                     "runtime": "serve_paper" if getattr(worker, "stock_execution", False) else "observation_only"},
            started_at=started_at,
        )
    except Exception as exc:
        LOG.warning("paper run start_run failed: %s", type(exc).__name__)
        return None


def _feed_state(worker, logger):
    """Per-run dedupe memory so unchanged skips/blockers are not re-written every cycle."""
    state = getattr(worker, "_paper_feed_state", None)
    if not isinstance(state, dict) or state.get("run_key") != logger.run_key:
        state = {"run_key": logger.run_key, "blockers": None, "skip": {}, "crypto_refusals": {},
                 "crypto_fills": {}, "crypto_fill_seq": 0,
                 "day_trade_orders": set(), "day_trade_exits": set()}
        worker._paper_feed_state = state
    return state


def _window_payload(decision):
    window = decision.get("window") if isinstance(decision.get("window"), list) else []
    window = window[-8:]
    payload = {
        "window": window,
        "window_start": window[0].get("t") if window and isinstance(window[0], dict) else None,
        "window_end": window[-1].get("t") if window and isinstance(window[-1], dict) else None,
    }
    for key in ("bid", "ask", "mid", "quote_at"):
        if decision.get(key) is not None:
            payload[key] = decision.get(key)
    return payload


def _confirmed_crypto_fill(decision):
    if not isinstance(decision, dict):
        return False
    client_id = decision.get("client_order_id")
    if (decision.get("action") not in {"buy", "sell"} or decision.get("side") != decision["action"]
            or not isinstance(client_id, str) or not re.fullmatch(r"mlab_[A-Za-z0-9]{1,40}", client_id)
            or decision.get("order_status") not in {"filled", "canceled", "expired"}):
        return False
    try:
        qty, price = (Decimal(str(decision[key])) for key in ("qty", "price"))
    except (InvalidOperation, KeyError, ValueError):
        return False
    return qty.is_finite() and qty > 0 and price.is_finite() and price > 0


def _queue_crypto_fills(worker, state, decisions, occurred_at):
    pending = state["crypto_fills"]
    for decision in decisions:
        if _confirmed_crypto_fill(decision):
            pending.setdefault(decision["client_order_id"], (decision, occurred_at, None))
    journal = getattr(worker, "journal", None)
    if journal is None:
        return
    for event in journal.events("crypto-paper", after=state["crypto_fill_seq"], event_type="crypto_paper_position"):
        payload = event["payload"]
        fill = payload.get("fill") if isinstance(payload, dict) else None
        if _confirmed_crypto_fill(fill) and fill["client_order_id"] == payload.get("client_order_id"):
            client_id = fill["client_order_id"]
            marker = "crypto-paper-feed-published:" + client_id
            if journal.event_by_key(marker) is None:
                # Prefer the cycle's display context when available. On
                # restart, the journal row contains the confirmed fill itself.
                if client_id in pending:
                    fill = pending[client_id][0]
                pending[client_id] = (fill, event["timestamp"], marker)
            else:
                pending.pop(client_id, None)
        state["crypto_fill_seq"] = event["seq"]


def record_crypto_paper(worker, logger, result):
    """Write crypto paper signal/entry/exit/stop/skip events. Raises on write failure."""
    crypto = result.get("crypto_paper")
    crypto = crypto if isinstance(crypto, dict) else {}
    state = _feed_state(worker, logger)
    run_key = logger.run_key
    cycle_id = str(result.get("cycle_id") or "unknown")
    at = result.get("completed_at")
    decisions = crypto.get("decisions") or []
    _queue_crypto_fills(worker, state, decisions, at)
    pending_fills = state["crypto_fills"]
    for order_id, (decision, fill_at, marker) in list(pending_fills.items()):
        _record_crypto_fill(logger, order_id, decision, fill_at)
        if marker is not None:
            worker.journal.append("crypto-paper", "crypto_paper_feed_published",
                                  {"client_order_id": order_id}, key=marker)
        del pending_fills[order_id]
        state["skip"].pop(decision.get("pair"), None)
        state["crypto_refusals"].pop(decision.get("pair"), None)
    skipped = crypto.get("skipped")
    if skipped:
        if state["skip"].get("*") != skipped:
            logger.log_trade_event("skip", payload={
                "symbol": None, "asset_class": "crypto", "reason": str(skipped),
                "blockers": [str(b) for b in (crypto.get("blockers") or [])][:20],
            }, event_key="skip:" + run_key + ":*:" + cycle_id, occurred_at=at)
            state["skip"]["*"] = skipped
        return
    state["skip"].pop("*", None)
    for decision in decisions:
        if not isinstance(decision, dict) or decision.get("action") in {"buy", "sell"}:
            continue
        pair = decision.get("pair")
        reason = str(decision.get("reason") or "unknown")
        base = _crypto_event_payload(decision)
        if decision.get("intent") in {"buy", "sell"} and reason != "crypto_order_pending":
            pattern = str(decision.get("signal_reason") or "unknown")
            broker_error = decision.get("broker_error")
            if isinstance(broker_error, dict):
                base["broker_error"] = {key: broker_error[key]
                                        for key in ("http_status", "broker_code", "message") if key in broker_error}
            signature = (reason, decision["intent"], pattern, base.get("broker_error"))
            if state["crypto_refusals"].get(pair) == signature:
                continue
            key = run_key + ":" + str(pair) + ":" + cycle_id
            logger.log_trade_event("signal", payload=dict(base, side=decision["intent"], pattern=pattern),
                                   event_key="signal:" + key, occurred_at=at)
            logger.log_trade_event("skip", payload=dict(base, side=decision["intent"], pattern=pattern,
                                                        order_refused=reason not in CRYPTO_RECONCILIATION_REASONS),
                                   event_key="skip:" + key, occurred_at=at)
            state["crypto_refusals"][pair] = signature
        else:
            if state["skip"].get(pair) == reason:
                continue
            logger.log_trade_event("skip", payload=base,
                                   event_key="skip:" + run_key + ":" + str(pair) + ":" + cycle_id, occurred_at=at)
            state["skip"][pair] = reason


def _crypto_event_payload(decision):
    payload = {"symbol": decision.get("pair"), "asset_class": "crypto", "rule": decision.get("rule"),
               "reason": str(decision.get("reason") or "unknown"), **_window_payload(decision)}
    if isinstance(decision.get("detail"), str) and decision["detail"]:
        payload["detail"] = decision["detail"][:80]
    return payload


CRYPTO_FILL_DETAIL_KEYS = ("fee_usd", "buy_fee_qty", "buy_fee_usd", "sell_fee_usd", "fee_source", "net_qty",
                           "allocated_cost_basis_usd", "broker_order_id", "filled_at", "order_status",
                           "mfe_bid", "mae_bid", "mfe_pct", "mae_pct", "mfe_usd", "mae_usd",
                           "excursion_tracked_since")


def _record_crypto_fill(logger, order_id, decision, at):
    action = decision["action"]
    trade = _crypto_event_payload(decision)
    trade.update(side=action, pattern=trade["reason"])
    for key in ("qty", "price", "stop_price", "entry_price", "pnl", "client_order_id",
                # Execution & Safety Foundation V2: actual fill and fee per fill, MFE/MAE per trade.
                *CRYPTO_FILL_DETAIL_KEYS):
        if decision.get(key) is not None:
            trade[key] = decision[key]
    if decision.get("price") is not None:
        trade["fill_price"] = decision["price"]
    key = "crypto:" + order_id
    logger.log_trade_event("signal", payload=trade, event_key="signal:" + key, occurred_at=at)
    kind = "entry" if action == "buy" else "exit"
    logger.log_trade_event(kind, payload=trade, event_key=kind + ":" + key, occurred_at=at)
    if action == "sell" and trade["reason"] == "stop_hit":
        logger.log_trade_event("stop", payload=trade, event_key="stop:" + key, occurred_at=at)
    logger.log_paper_order(client_order_id=order_id, side=action, symbol=decision.get("pair"),
                           qty=decision["qty"], status=decision["order_status"],
                           event_key="paper-order:crypto:" + order_id, occurred_at=at)


def record_day_trade_exits(worker, logger, result):
    day_trade = result.get("day_trade") or {}
    state = _feed_state(worker, logger)
    at = result.get("completed_at")
    actions = (action for action in day_trade.get("actions", ())
               if action.get("kind") == "day_trade_exit" and action.get("submitted"))
    for action in actions:
        client_id = action.get("client_order_id")
        if client_id and client_id not in state["day_trade_orders"]:
            logger.log_paper_order(client_order_id=client_id, side="sell", symbol=action["symbol"],
                                   qty=action["qty"], status="submitted",
                                   event_key="paper-order:day-trade:" + client_id, occurred_at=at)
            state["day_trade_orders"].add(client_id)
    for fill in day_trade.get("exit_fills", ()):
        client_id = fill["client_order_id"]
        occurred_at = fill.get("filled_at") or at
        if client_id not in state["day_trade_exits"]:
            logger.log_trade_event(
                "exit", payload=dict(fill, side="sell", asset_class="stock",
                                     strategy_version=day_trade.get("profile")),
                event_key="exit:day-trade:" + client_id, occurred_at=occurred_at)
            state["day_trade_exits"].add(client_id)
        if client_id not in state["day_trade_orders"]:
            # If no acknowledgement was logged, the confirmed fill also proves submission.
            logger.log_paper_order(client_order_id=client_id, side="sell", symbol=fill["symbol"],
                                   qty=fill["qty"], status=fill["status"],
                                   event_key="paper-order:day-trade:" + client_id, occurred_at=occurred_at)
            state["day_trade_orders"].add(client_id)


def record_day_trade_entries(worker, logger, result):
    """Log submitted day-trade (stock) entry orders as entry + paper_order rows.

    Mirrors record_day_trade_exits: event keys ``entry:day-trade:<client_id>`` and
    ``paper-order:day-trade:<client_id>`` are stable per broker client_order_id, and
    paper_events ignores duplicate (owner_id, event_key), so re-logging is a no-op.
    Telemetry only; never places, changes or cancels an order.
    """
    day_trade = result.get("day_trade") or {}
    state = _feed_state(worker, logger)
    state.setdefault("day_trade_entries", set())
    at = result.get("completed_at")
    for action in day_trade.get("actions", ()) or ():
        if not isinstance(action, dict):
            continue
        if action.get("kind") != "day_trade_entry" or action.get("submitted") is not True:
            continue
        client_id = action.get("client_order_id")
        if not client_id or not action.get("symbol"):
            continue
        if client_id in state["day_trade_entries"]:
            continue
        payload = {"symbol": action["symbol"], "side": "buy", "qty": action.get("qty"),
                   "client_order_id": client_id, "asset_class": "stock",
                   "pattern": action.get("pattern"), "strategy_version": day_trade.get("profile")}
        if action.get("limit_price") is not None:
            payload["limit_price"] = str(action["limit_price"])
        details = action.get("entry_details")
        if isinstance(details, dict):
            for key in ("stop_price", "target_price", "setup_id", "strategy", "timeframe",
                        "signal_at", "order_observed_at", "submitted_at", "fill_price"):
                value = details.get(key)
                payload[key] = None if value is None else str(value)
            if payload.get("pattern") is None and details.get("pattern") is not None:
                payload["pattern"] = details["pattern"]
        logger.log_trade_event("entry", payload=payload,
                               event_key="entry:day-trade:" + str(client_id), occurred_at=at)
        if client_id not in state["day_trade_orders"]:
            logger.log_paper_order(client_order_id=client_id, side="buy", symbol=action["symbol"],
                                   qty=action.get("qty"), status="submitted",
                                   event_key="paper-order:day-trade:" + str(client_id), occurred_at=at)
            state["day_trade_orders"].add(client_id)
        state["day_trade_entries"].add(client_id)


def _signal_metrics(decision):
    """Logged metrics for a large-cap session decision: risk flag plus the
    telemetry-only rvol / min_rvol attached by PaperSession (see _rvol_log_metrics)."""
    metrics = {"risk_accepted": (decision.get("risk") or {}).get("accepted")}
    rvol_log = decision.get("rvol_log")
    if isinstance(rvol_log, dict):
        for key in ("rvol", "min_rvol", "rvol_unavailable"):
            if key in rvol_log:
                metrics[key] = rvol_log[key]
    return metrics


def record_day_trade_quote_fallback(logger, result, cycle_id):
    """OBSERVE-ONLY day-trade / market-movers IEX quote fallback records.

    One signal_evaluated row per record (bounded by the session), always
    accepted=false, observe_only=true, order_path=none. Never an order event."""
    day_trade = result.get("day_trade") or {}
    for index, fallback in enumerate(day_trade.get("quote_fallback_observations") or ()):
        if not isinstance(fallback, dict) or fallback.get("observe_only") is not True:
            continue
        symbol = fallback.get("symbol")
        logger.log_signal_evaluated(
            symbol=symbol,
            accepted=False,
            reasons=tuple(fallback.get("reasons") or ()),
            metrics={"quote_fallback": True, "observe_only": True, "order_path": "none",
                     "path": fallback.get("path"), "watch_policy": fallback.get("watch_policy"),
                     "strategy_version": day_trade.get("profile"), "pattern": fallback.get("pattern"),
                     "fallback_mode": fallback.get("mode"), "trigger": fallback.get("trigger"),
                     "would_accept": fallback.get("would_accept") is True,
                     "proxy_source": fallback.get("proxy_source"),
                     "last_trade_price": fallback.get("last_trade_price"),
                     "last_trade_age_seconds": fallback.get("last_trade_age_seconds"),
                     "spread_proxy": fallback.get("spread_proxy"),
                     "spread_proxy_bps": fallback.get("spread_proxy_bps"),
                     "synthetic_ask_above_entry_limit": fallback.get("synthetic_ask_above_entry_limit"),
                     "risk_caps_evaluated": False,
                     "real_outcome": fallback.get("real_outcome")},
            event_key=("quote-fallback:day-trade:" + logger.run_key + ":" + cycle_id + ":" + str(symbol)
                       + ":" + str(index)),
            occurred_at=result.get("completed_at"),
        )


def record_candle_decisions(worker, logger):
    """Ship at most 250 candles per cycle, with a durable replay cursor."""
    if getattr(worker, "day_trade", None) is None or not hasattr(worker, "journal"):
        return
    from .day_trade_session import CANDLE_JOURNAL_EVENT, CANDLE_JOURNAL_RUN

    journal = worker.journal
    checkpoint_kind = "paper_candle_export_checkpoint"
    checkpoint = journal.latest(checkpoint_kind, CANDLE_JOURNAL_RUN)
    progress = checkpoint["payload"] if checkpoint else {"seq": 0, "offset": 0}
    offset = progress["offset"]
    after = progress["seq"] - (1 if offset else 0)
    batches = journal.events(CANDLE_JOURNAL_RUN, after=after, limit=1, event_type=CANDLE_JOURNAL_EVENT)
    if not batches:
        return
    batch = batches[0]
    source = batch["payload"]
    decisions = source["decisions"][offset:offset + 250]
    logger.log_candle_decisions(batch_id=batch["event_id"], offset=offset,
                                profile=source["profile"], decisions=decisions)
    next_offset = offset + len(decisions)
    if next_offset == len(source["decisions"]):
        next_offset = 0
    progress = {"seq": batch["seq"], "offset": next_offset}
    journal.append(CANDLE_JOURNAL_RUN, checkpoint_kind, progress,
                   key=f"candle-export:{batch['event_id']}:{next_offset}")


def record_cycle(worker, result):
    logger = getattr(worker, "paper_run_logger", None)
    if logger is None or not getattr(logger, "enabled", False):
        return
    retry_at = getattr(worker, "_paper_run_retry_at", None)
    if retry_at is not None and monotonic() >= retry_at and (
            not logger.run_id or worker._paper_run_recovery_pending):
        start_session(worker, retry=True)
    if not getattr(logger, "run_id", None):
        return
    try:
        # Trade events first: they matter most. Any write failure stops the rest
        # of this cycle's writes so a slow Supabase cannot stall the loop further.
        record_crypto_paper(worker, logger, result)
        record_day_trade_exits(worker, logger, result)
        record_day_trade_entries(worker, logger, result)
    except Exception as exc:
        LOG.warning("paper run trade-event logging failed: %s", type(exc).__name__)
        return
    if (getattr(worker, "day_trade", None) is not None
            and monotonic() >= getattr(worker, "_paper_candle_retry_at", 0)):
        try:
            record_candle_decisions(worker, logger)
        except Exception as exc:
            worker._paper_candle_retry_at = monotonic() + 60
            LOG.warning("paper candle-decision logging failed: %s", type(exc).__name__)
    try:
        state = _feed_state(worker, logger)
        cycle_id = result.get("cycle_id") or "unknown"
        day_trade = getattr(worker, "day_trade", None)
        if day_trade is not None and hasattr(day_trade, "take_scan_event"):
            scan_event = day_trade.take_scan_event()
            if scan_event:
                logger.log_scanner_picks(
                    payload=scan_event,
                    event_key="scanner-picks:" + logger.run_key + ":" + str(scan_event.get("scanned_at") or cycle_id),
                    occurred_at=scan_event.get("scanned_at") or result.get("completed_at"),
                )
        status = "error" if result.get("error_code") else ("halted" if result.get("halted") else "observing")
        logger.log_heartbeat(
            status=status,
            extra={
                "cycle_id": cycle_id,
                "cloud_state_published": result.get("cloud_state_published"),
                "broker_verified": (result.get("broker") or {}).get("verified"),
            },
            event_key="heartbeat:" + logger.run_key + ":" + cycle_id,
            occurred_at=result.get("completed_at"),
        )
        blockers = sorted(str(b) for b in (result.get("blockers") or []))
        # Only write blockers when the set changes; unchanged sets were the
        # bulk of paper_events growth (about 6 rows per cycle).
        logged_blockers = blockers if blockers != state.get("blockers") else []
        details = result.get("blocker_details") if isinstance(result.get("blocker_details"), dict) else {}
        for blocker in logged_blockers:
            reason = _map_blocker(blocker)
            extra = {"context": details[blocker]} if isinstance(details.get(blocker), dict) else {}
            logger.log_blocker(
                reason,
                detail=blocker,
                event_key="blocker:" + logger.run_key + ":" + cycle_id + ":" + str(blocker)[:80],
                occurred_at=result.get("completed_at"),
                **extra,
            )
        state["blockers"] = blockers
        session = result.get("session") or {}
        for index, decision in enumerate(session.get("decisions") or []):
            symbol = decision.get("symbol")
            strategy = decision.get("strategy") or {}
            logger.log_signal_evaluated(
                symbol=symbol,
                accepted=bool(strategy.get("accepted")),
                reasons=tuple(strategy.get("reasons") or ()),
                metrics=_signal_metrics(decision),
                event_key="signal:" + logger.run_key + ":" + cycle_id + ":" + str(symbol) + ":" + str(index),
                occurred_at=result.get("completed_at"),
            )
            fallback = decision.get("quote_fallback_observation")
            if isinstance(fallback, dict) and fallback.get("observe_only") is True:
                logger.log_signal_evaluated(
                    symbol=symbol,
                    accepted=False,
                    reasons=tuple(fallback.get("reasons") or ()),
                    metrics={"quote_fallback": True, "observe_only": True, "order_path": "none",
                             "fallback_mode": fallback.get("mode"), "trigger": fallback.get("trigger"),
                             "would_accept": fallback.get("would_accept") is True,
                             "proxy_source": fallback.get("proxy_source"),
                             "last_trade_price": fallback.get("last_trade_price"),
                             "spread_proxy": fallback.get("spread_proxy"),
                             "real_quote_reasons": list(strategy.get("reasons") or ())},
                    event_key="quote-fallback:" + logger.run_key + ":" + cycle_id + ":" + str(symbol) + ":" + str(index),
                    occurred_at=result.get("completed_at"),
                )
        record_day_trade_quote_fallback(logger, result, cycle_id)
        for action in session.get("actions") or []:
            if action.get("kind") in {"paper_entry_intent", "paper_exit_intent"} and action.get("submitted"):
                intent = action.get("intent") or {}
                logger.log_paper_order(
                    client_order_id=str(intent.get("setup_id") or action.get("kind")),
                    side=intent.get("side") or ("buy" if "entry" in action.get("kind", "") else "sell"),
                    symbol=intent.get("symbol"),
                    qty=intent.get("qty"),
                    status="submitted",
                    event_key="paper-order:" + logger.run_key + ":" + cycle_id + ":" + str(intent.get("setup_id")),
                    occurred_at=result.get("completed_at"),
                )
    except Exception as exc:
        LOG.warning("paper run cycle logging failed: %s", type(exc).__name__)


def close_session(worker, *, status="stopped"):
    logger = getattr(worker, "paper_run_logger", None)
    if logger is None:
        return
    try:
        if getattr(logger, "run_id", None):
            logger.close_run(status=status, summary={"instance_id": worker.instance_id})
    except Exception as exc:
        LOG.warning("paper run close_run failed: %s", type(exc).__name__)


def _map_blocker(code):
    text = str(code)
    mapping = {
        "watchlist_outside_strategy_universe": "watchlist_outside_strategy_universe",
        "gated_preset_disabled": "gated_preset_disabled",
        "paper_execution_not_enabled": "paper_trading_disabled",
        "paper_trading": "paper_trading_disabled",
        "live_mode": "live_mode_rejected",
        "cloud_worker_not_configured": "supabase_unavailable",
        "cloud_state_publication_failed": "supabase_unavailable",
    }
    for key, value in mapping.items():
        if key in text:
            return value
    if "universe" in text or "watchlist_outside" in text:
        return "off_universe_symbol"
    return "other"
