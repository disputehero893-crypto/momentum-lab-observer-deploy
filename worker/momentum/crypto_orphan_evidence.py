"""Bounded paper-broker history proof for unresolved crypto requests."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from time import monotonic

from .activities import timestamp_parts
from .alpaca import BrokerError


MAX_HISTORY_PAGES = 12


class IncompleteHistory(ValueError):
    pass


def _matching_pair(row, pair):
    return row.get("symbol") in {pair, pair.replace("/", "")}


def _order_history(provider, pair, after, until, deadline):
    """A full first page requires the order-ID cursor, never a time-only cursor."""
    start, end = timestamp_parts(after)[1], timestamp_parts(until)[1]
    last_time = start
    seen = set()
    recorded = []
    for page_number in range(MAX_HISTORY_PAGES):
        if monotonic() > deadline:
            break
        params = {"after": after, "until": until} if page_number == 0 else {"after_order_id": cursor}
        rows = provider.historical_crypto_order_page(pair, **params)
        crossed_end = False
        for row in rows:
            ident = row.get("id")
            submitted = timestamp_parts(row.get("submitted_at"))[1]
            if (not isinstance(ident, str) or not ident or ident in seen or submitted < last_time
                    or not isinstance(row.get("symbol"), str) or not row["symbol"]
                    or (pair is not None and not _matching_pair(row, pair)) or row.get("asset_class") != "crypto"):
                raise IncompleteHistory("incomplete_order_pagination")
            if page_number == 0 and not start < submitted < end:
                raise IncompleteHistory("order_outside_bounded_window")
            seen.add(ident)
            last_time = submitted
            if submitted >= end:
                crossed_end = True
            else:
                recorded.append((submitted, row))
        if len(rows) < 500 or crossed_end:
            return recorded
        cursor = rows[-1]["id"]
    raise IncompleteHistory("incomplete_order_pagination")


def _acknowledged_order_controls(journal):
    """Broker submissions, or closed intervals that enclose a legacy submission."""
    acknowledgments = journal.events(run_id="crypto-paper", event_type="crypto_paper_order_acknowledged")
    if not acknowledgments:
        return []
    requests = {}
    for event in journal.events(run_id="crypto-paper", event_type="crypto_paper_order_requested"):
        payload = event["payload"]
        request = payload.get("request") if isinstance(payload, dict) else None
        if isinstance(request, dict) and isinstance(request.get("client_order_id"), str):
            requests[request["client_order_id"]] = (request.get("symbol"), payload.get("observed_at") or event["timestamp"])

    controls = []
    for event in acknowledgments:
        payload = event["payload"]
        client_id = payload.get("client_order_id") if isinstance(payload, dict) else None
        if not isinstance(client_id, str) or not client_id:
            continue
        order = payload.get("order") if isinstance(payload.get("order"), dict) else {}
        request_symbol, request_at = requests.get(client_id, (None, None))
        symbol = order.get("symbol") or request_symbol
        if not isinstance(symbol, str):
            continue
        try:
            if order.get("submitted_at"):
                lower = upper = timestamp_parts(order["submitted_at"])[1]
            else:
                upper = timestamp_parts(event["timestamp"])[1]
                lower = timestamp_parts(request_at)[1] if request_at else upper
        except (TypeError, ValueError, OverflowError):
            continue
        if lower <= upper:
            controls.append((symbol.replace("/", ""), client_id, order.get("id"), lower, upper))
    return controls


def _verify_order_filter(provider, pair, after, until, orders, controls, unfiltered_cache, deadline):
    start, end = timestamp_parts(after)[1], timestamp_parts(until)[1]
    pair_controls = [(client, broker) for symbol, client, broker, lower, upper in controls
                     if pair.replace("/", "") == symbol and start < lower <= upper < end]
    if pair_controls:
        if not all(any(row.get("client_order_id") == client and (not broker or row["id"] == broker)
                       for _, row in orders) for client, broker in pair_controls):
            raise IncompleteHistory("order_history_filter_unverified")
        return "journal_acknowledged_order"

    key = (after, until)
    try:
        if key not in unfiltered_cache:
            unfiltered_cache[key] = _order_history(provider, None, after, until, deadline)
        expected = {row["id"]: (stamp, row.get("client_order_id")) for stamp, row in unfiltered_cache[key]
                    if _matching_pair(row, pair)}
    except (ArithmeticError, BrokerError, TypeError, ValueError):
        raise IncompleteHistory("order_history_filter_unverified") from None
    if {row["id"]: (stamp, row.get("client_order_id")) for stamp, row in orders} != expected:
        raise IncompleteHistory("order_history_filter_unverified")
    return "unfiltered_crypto_order_history"


def _fill_history(provider, after, until, deadline, account_id):
    """Alpaca's activity endpoint has no symbol filter, so match locally."""
    cursor = None
    start, end = timestamp_parts(after)[1], timestamp_parts(until)[1]
    last_time = start
    seen = set()
    recorded = []
    for _ in range(MAX_HISTORY_PAGES):
        if monotonic() > deadline:
            break
        rows = provider.historical_crypto_fill_page(after=after, until=until, page_token=cursor)
        if not rows:
            return recorded
        for row in rows:
            ident = row.get("id")
            try:
                executed = timestamp_parts(row.get("transaction_time"))[1]
            except (TypeError, ValueError):
                raise IncompleteHistory("fill_execution_timestamp_unverified") from None
            if (not isinstance(ident, str) or not ident or ident in seen
                    or row.get("activity_type") != "FILL" or not isinstance(row.get("symbol"), str)
                    or ("account_id" in row and row["account_id"] != account_id)):
                raise IncompleteHistory("incomplete_fill_pagination")
            if not last_time <= executed <= end:
                raise IncompleteHistory("fill_outside_ordered_window")
            seen.add(ident)
            last_time = executed
            recorded.append((executed, row))
        cursor = rows[-1]["id"]
    raise IncompleteHistory("incomplete_fill_pagination")


def _quantity(value):
    if type(value) not in {str, int} or len(str(value)) > 48:
        raise ValueError("invalid fill quantity")
    quantity = Decimal(str(value))
    if (not quantity.is_finite() or not 0 < quantity <= 10**18
            or quantity.as_tuple().exponent < -18):
        raise ValueError("invalid fill quantity")
    return quantity


def _recorded_fills(journal):
    by_client_id, by_broker_id = {}, {}
    for event in journal.events(run_id="crypto-paper", event_type="crypto_paper_position"):
        payload = event.get("payload")
        fill = payload.get("fill") if isinstance(payload, dict) else None
        if not isinstance(fill, dict):
            continue
        client_id = fill.get("client_order_id")
        if not isinstance(client_id, str) or fill.get("side") not in {"sell", "buy"}:
            continue
        try:
            quantity = _quantity(fill.get("gross_qty") or fill.get("qty"))
        except (ArithmeticError, ValueError):
            continue
        info = (fill.get("pair") or payload.get("pair"), fill["side"], quantity)
        by_client_id[client_id] = info
        broker_id = fill.get("broker_order_id")
        if not isinstance(broker_id, str) or not broker_id:
            ack = journal.event_by_key("crypto-paper-ack:" + client_id)
            order = ack["payload"].get("order") if ack else None
            if isinstance(order, dict) and order.get("client_order_id") == client_id:
                broker_id = order.get("id")
        if isinstance(broker_id, str) and broker_id:
            by_broker_id[broker_id] = info
    return by_client_id, by_broker_id


def _all_fills_accounted(pair, orders, fills, journal_fills):
    by_client_id, by_broker_id = journal_fills
    clients = {order["id"]: order.get("client_order_id") for _, order in orders}
    totals = defaultdict(Decimal)
    for fill in fills:
        broker_id = fill.get("order_id")
        if not isinstance(broker_id, str) or not broker_id:
            return False
        recorded = by_broker_id.get(broker_id) or by_client_id.get(clients.get(broker_id))
        if not recorded or recorded[:2] != (pair, fill.get("side")):
            return False
        try:
            totals[broker_id] += _quantity(fill.get("qty"))
        except (ArithmeticError, ValueError):
            return False
        if totals[broker_id] > recorded[2]:
            return False
    return True


def _group_windows(rows):
    group, after, until = [], None, None
    for row in sorted(rows, key=lambda item: item[1]):
        if group and row[1] > until:
            yield group, after, until
            group = []
        after = after if group else row[1]
        until = max(until, row[2]) if group else row[2]
        group.append(row)
    if group:
        yield group, after, until


def verify_missing_requests(provider, journal, missing, *, now, deadline, account_id):
    """Return per-request bounded evidence, never promote a 404 alone."""
    result = {}
    grouped = defaultdict(list)
    for ident, row in missing.items():
        requested = row.get("requested_at")
        until = requested + timedelta(days=1) if requested is not None else None
        if until is None or until > now:
            result[ident] = {"status": "request_history_window_unavailable", "lookup_404": True}
            continue
        grouped[row["pair"]].append((ident, requested - timedelta(minutes=5), until))
    journal_fills = _recorded_fills(journal) if grouped else ({}, {})
    controls = _acknowledged_order_controls(journal) if grouped else []
    fill_cache, unfiltered_cache = {}, {}
    for pair, rows in grouped.items():
        for group, after, until in _group_windows(rows):
            try:
                orders = _order_history(provider, pair, after, until, deadline)
                checked_by = _verify_order_filter(provider, pair, after, until, orders, controls, unfiltered_cache, deadline)
                if (after, until) not in fill_cache:
                    fill_cache[after, until] = _fill_history(provider, after, until, deadline, account_id)
                fills = [(stamp, fill) for stamp, fill in fill_cache[after, until] if _matching_pair(fill, pair)]
            except (ArithmeticError, AttributeError, BrokerError, TypeError, ValueError) as exc:
                for ident, _, _ in group:
                    result[ident] = {"status": str(exc) if isinstance(exc, IncompleteHistory)
                                     else "paper_history_unavailable_or_incomplete", "lookup_404": True}
                continue
            for ident, start, end in group:
                start_ns, end_ns = timestamp_parts(start)[1], timestamp_parts(end)[1]
                relevant_orders = [(stamp, order) for stamp, order in orders if start_ns <= stamp <= end_ns]
                relevant_fills = [fill for stamp, fill in fills if start_ns <= stamp <= end_ns]
                if any(order.get("client_order_id") == ident for _, order in orders):
                    status = "matching_historical_order"
                elif any(not isinstance(order.get("client_order_id"), str) or not order["client_order_id"].strip()
                         for _, order in relevant_orders):
                    status = "historical_order_missing_client_id"
                elif not _all_fills_accounted(pair, orders, relevant_fills, journal_fills):
                    status = "unaccounted_broker_fill"
                else:
                    status = "eligible_not_sent"
                result[ident] = {"status": status, "lookup_404": True, "orders_complete": True,
                                 "order_history_filter_checked_by": checked_by,
                                 "fills_complete": True, "orders_in_window": len(relevant_orders),
                                 "pair_fills_in_scan": len(relevant_fills), "after": start.isoformat(),
                                 "until": end.isoformat()}
    return result
