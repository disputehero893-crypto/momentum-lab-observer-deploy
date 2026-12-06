"""Authenticated paper entry resume and crypto protective-exit authorization.

The ordinary halt endpoints still refuse ``enabled=false``
(``remote_resume_is_not_supported``). The owner-scoped server role can queue
``resume_entries`` to clear the latch or ``resume_crypto_exits`` to authorize
protective crypto sells while the latch stays on. Resume commands require a
freshly verified paper account.

Nothing here reads, logs or publishes a credential. The configuration hash it
reports is a digest of non-secret settings only (see ``Config.review_hash``).
"""
from datetime import datetime
import re

from .config import PAPER_API_HOST

RESUME_KIND = "resume_entries"
CRYPTO_EXIT_RESUME_KIND = "resume_crypto_exits"
CRYPTO_EXIT_EVENT = "crypto_protective_exits_authorized"
RESUME_MAX_AGE_SECONDS = 900
PAPER_ORIGIN = "https://paper-api.alpaca.markets"
_REASON_UNSAFE = re.compile(r"[^A-Za-z0-9 _:.,/()+-]")
REFUSALS = frozenset({
    "not_paper_mode", "live_execution_host_refused", "paper_configuration_blocked",
    "config_hash_mismatch", "broker_paper_check_failed", "kill_switch_unreadable",
    "emergency_flatten_requires_review", "superseded_by_halt", "resume_request_expired",
    "resume_request_from_future", "resume_check_failed",
    "superseded_by_crypto_reconciliation",
    "superseded_by_crypto_exit_resume", "crypto_reconciliation_review_required",
    "crypto_execution_disabled",
})


def _aware_timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("A timezone-aware control timestamp is required")
    return stamp


def _protective_review_complete(report):
    version = report.get("version")
    if type(version) is not int:
        return False
    if version == 2:
        # Old receipts did not distinguish review of the position from review of the exit.
        return report.get("remaining_review_required") is False
    outstanding = report.get("remaining_order_count")
    return (version == 3 and report.get("protective_exits_review_required") is False
            and type(outstanding) is int and outstanding == 0)


def _crypto_exit_context(journal):
    from .crypto_orphans import REPORT_EVENT

    halt = journal.latest("kill_switch_changed", "control")
    if (halt is None or halt["payload"].get("enabled") is not True
            or halt["payload"].get("flatten_requested") is not False):
        return None
    applied = journal.latest(REPORT_EVENT, "control")
    binding = journal.event_by_key("observation:account-binding")
    if applied is None or binding is None:
        return None
    payload, account = applied["payload"], binding["payload"]
    report = payload.get("report", {})
    if (applied["seq"] <= halt["seq"] or payload.get("halt_id") != halt["event_id"]
            or report.get("mode") != "paper" or report.get("outcome") != "applied"
            or not _protective_review_complete(report) or report.get("orders_placed") != 0
            or account.get("environment") != "paper" or not account.get("account_id")
            or not account.get("owner_user_id") or account["account_id"] != payload.get("account_id")
            or account["owner_user_id"] != payload.get("owner_id")):
        return None
    _aware_timestamp(applied["timestamp"])
    return {"halt_id": halt["event_id"], "reconciliation_id": applied["event_id"],
            "owner_id": account["owner_user_id"], "account_id": account["account_id"]}


def crypto_exits_permitted(journal):
    """True only for the current ordinary halt, paper account and reviewed correction."""
    try:
        context = _crypto_exit_context(journal)
        permit = journal.latest(CRYPTO_EXIT_EVENT, "control") if context else None
        if not permit or any(permit["payload"].get(key) != value for key, value in context.items()):
            return False
        _aware_timestamp(permit["timestamp"])
        current_halt = journal.latest("kill_switch_changed", "control")
        return bool(current_halt and current_halt["event_id"] == context["halt_id"])
    except Exception:
        return False


def authorize_crypto_exits(journal, *, command_id, nonce, owner_id, timestamp):
    context = _crypto_exit_context(journal)
    if context is None or context["owner_id"] != owner_id:
        return False
    _aware_timestamp(timestamp)
    payload = {**context, "command_id": command_id, "nonce": nonce}
    events = [("control", CRYPTO_EXIT_EVENT, payload, "crypto-exits:" + command_id)]
    return (journal.append_while_halted(events, halt_id=context["halt_id"], timestamp=timestamp)
            and crypto_exits_permitted(journal))


def safe_reason(value):
    """Bounded, printable latch reason. Never a secret: reasons are worker codes."""
    if value is None:
        return None
    text = _REASON_UNSAFE.sub("_", str(value))[:120]
    return text or None


def control_report(journal):
    """The latch as the dashboard and /health may show it. Fails closed."""
    try:
        state = journal.kill_switch() if journal is not None else None
        if not isinstance(state, dict):
            raise ValueError
        return {"enabled": state.get("enabled") is not False,
                "flatten_requested": state.get("flatten_requested") is True,
                "reason": safe_reason(state.get("reason"))}
    except Exception:
        return {"enabled": True, "flatten_requested": True, "reason": "journal_unreadable_fail_closed"}


def config_report(config):
    """match / mismatch / unset for PAPER_REVIEWED_CONFIG_HASH, plus blocker codes.

    The computed digest covers non-secret settings only, so the owner can
    approve the exact value when it does not match. Keys never enter it.
    """
    try:
        computed = config.review_hash()
        reviewed = config.paper_reviewed_config_hash or ""
        status = "unset" if not reviewed else ("match" if reviewed == computed else "mismatch")
        blockers = sorted(set(str(code) for code in config.paper_blockers()))
        return {"hash_status": status, "computed_hash": computed, "blockers": blockers}
    except Exception:
        return {"hash_status": "unavailable", "computed_hash": None, "blockers": ["paper_configuration_unreadable"]}


def resume_refusal(config, journal, *, broker_verified, halt_seen, created_at, now, exits_only=False):
    """Return None when a resume may proceed, else one refusal code."""
    try:
        if getattr(config, "mode", None) != "paper":
            return "not_paper_mode"
        if PAPER_API_HOST != PAPER_ORIGIN:
            return "live_execution_host_refused"
        from .crypto_execution import PAPER_HOST
        if PAPER_HOST != "paper-api.alpaca.markets":
            return "live_execution_host_refused"
        report = config_report(config)
        if report["hash_status"] != "match":
            return "config_hash_mismatch"
        if report["blockers"]:
            return "paper_configuration_blocked"
        if broker_verified is not True:
            return "broker_paper_check_failed"
        if halt_seen:
            return "superseded_by_halt"
        age = (now - created_at).total_seconds()
        if age < -5:
            return "resume_request_from_future"
        if age > RESUME_MAX_AGE_SECONDS:
            return "resume_request_expired"
        state = journal.kill_switch()
        if not isinstance(state, dict) or state.get("reason") == "journal_payload_unreadable_fail_closed":
            return "kill_switch_unreadable"
        if state.get("flatten_requested") is True:
            return "emergency_flatten_requires_review"
        from .crypto_orphans import REPORT_EVENT
        latest = journal.latest(REPORT_EVENT, "control")
        if latest and created_at <= _aware_timestamp(latest["timestamp"]):
            return "superseded_by_crypto_reconciliation"
        last_exit_resume = journal.latest(CRYPTO_EXIT_EVENT, "control")
        if last_exit_resume and created_at <= _aware_timestamp(last_exit_resume["timestamp"]):
            return "superseded_by_crypto_exit_resume"
        if exits_only:
            if getattr(config, "crypto_paper_execution_enabled", None) is not True:
                return "crypto_execution_disabled"
            if _crypto_exit_context(journal) is None:
                return "crypto_reconciliation_review_required"
        return None
    except Exception:
        return "resume_check_failed"
