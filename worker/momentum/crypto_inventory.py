"""Pair-scoped restrictions from the last applied paper inventory review."""
from decimal import Decimal


REPORT_EVENT = "crypto_orphan_reconciliation"
EXCESS_STATUSES = frozenset({"broker_excess_review_required", "broker_dust_ignored", "broker_excess_ignored"})
SELL_REVIEW_STATUSES = frozenset({"position_mismatch_review_required", "unresolved_request_preserved"})


def recovered_inventory(journal):
    if journal is None:
        return {}
    for event in reversed(journal.events("control", event_type=REPORT_EVENT)):
        report = event["payload"].get("report", {})
        if report.get("outcome") != "applied":
            continue
        restrictions = {}
        for row in report.get("positions", ()):
            status = row["status"]
            if "quarantined_broker_qty" in row:
                reserve = Decimal(row["quarantined_broker_qty"])
            elif status == "broker_excess_review_required" and {"broker_qty", "journal_qty"} <= row.keys():
                reserve = Decimal(row["broker_qty"]) - Decimal(row["journal_qty"])
            else:
                reserve = Decimal(0)
            if not reserve.is_finite() or reserve < 0:
                raise ValueError("invalid recovered crypto reserve")
            if reserve > 0 or status in EXCESS_STATUSES | SELL_REVIEW_STATUSES:
                restrictions[row["pair"]] = (status, reserve)
        return restrictions
    return {}
