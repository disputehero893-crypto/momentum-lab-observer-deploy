"""PAPER-ONLY Alpaca crypto orders.

The only trading host this module will call is https://paper-api.alpaca.markets.
https://api.alpaca.markets is refused before any request is built. Order placement
is off unless CRYPTO_PAPER_EXECUTION_ENABLED is true, and even then it uses the
same paper lock as equity orders: MOMENTUM_MODE=paper, PAPER_TRADING_ENABLED,
PAPER_REVIEWED_CONFIG_HASH, and an empty Config.paper_blockers() list.

Crypto-specific differences from the equity adapter: slash symbols (BTC/USD),
fractional qty, 24/7 (no equity session or extended_hours), and time_in_force
gtc or ioc. Risk still goes through check_paper_intent plus RiskConfig.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4

from .config import PAPER_API_HOST
from .crypto_costs import net_stop_bid, planned_unit_loss, round_qty_down
from .crypto_inventory import SELL_REVIEW_STATUSES, recovered_inventory
from .crypto_paper_strategy import PROTECTIVE_REASONS
from .journal import IdempotencyConflict
from .paper_risk import (
    CRYPTO_PAPER_FEED, CRYPTO_PAPER_PAIRS, PaperIntent, RiskLimits, RiskState,
    check_paper_intent,
)
from .risk import RiskConfig

PAPER_HOST = "paper-api.alpaca.markets"
LIVE_HOST = "api.alpaca.markets"
PAPER_ORIGIN = "https://paper-api.alpaca.markets"
ORDER_PATH = "/v2/orders"
CLIENT_ID = re.compile(r"^mlab_[A-Za-z0-9]{8,40}$")
_PUBLIC_ORDER_KEYS = (
    "id", "client_order_id", "symbol", "qty", "side", "type",
    "time_in_force", "limit_price", "status", "asset_class",
    "filled_qty", "filled_avg_price",
    "filled_at", "submitted_at", "updated_at",
)
_LOOKUP_PATH = ORDER_PATH + ":by_client_order_id?client_order_id="
_ORDER_ID = re.compile(r"[A-Za-z0-9-]{1,80}")
_ASSET_READ = re.compile(r"/v2/(?:positions|assets)/[A-Z0-9]{1,32}USD\Z")


class CryptoPaperError(RuntimeError):
    """Fixed message only. Never a broker body, header, or credential."""

    def __init__(self, message="crypto_paper_order_refused", *, detail=None, outcome=None):
        super().__init__(message)
        self.detail = detail
        self.outcome = outcome


class CryptoPaperHostError(CryptoPaperError):
    def __init__(self, message="crypto_order_host_refused"):
        super().__init__(message)


class CryptoPaperDisabled(CryptoPaperError):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise CryptoPaperError("crypto_order_redirect_refused")


def _bare_host(value):
    if not isinstance(value, str) or not value:
        return ""
    text = value.strip()
    if "://" in text:
        host = urlsplit(text).hostname or ""
    else:
        host = text
        if "@" in host:
            host = host.rsplit("@", 1)[1]
        host = host.split(":", 1)[0]
    return host.lower().rstrip(".")


def _is_live_host(value):
    return _bare_host(value) == LIVE_HOST


def assert_paper_crypto_order_url(url):
    """Allow only the exact paper orders URL. The live trading host never passes."""
    if not isinstance(url, str) or not url or len(url) > 2048:
        raise CryptoPaperHostError("crypto_order_host_refused")
    if any(ch in url for ch in ("\\", "\n", "\r", "\x00", " ", "\t")):
        raise CryptoPaperHostError("crypto_order_host_refused")
    if _is_live_host(url):
        raise CryptoPaperHostError("live_trading_host_refused")
    parts = urlsplit(url)
    if _is_live_host(parts.hostname) or _is_live_host(parts.netloc):
        raise CryptoPaperHostError("live_trading_host_refused")
    if parts.scheme != "https" or parts.fragment or parts.query or ";" in parts.path:
        raise CryptoPaperHostError("crypto_order_host_refused")
    if parts.netloc != PAPER_HOST or parts.hostname != PAPER_HOST:
        raise CryptoPaperHostError("crypto_order_host_refused")
    if parts.port is not None or parts.username is not None or parts.password is not None:
        raise CryptoPaperHostError("crypto_order_host_refused")
    if parts.path != ORDER_PATH or ".." in parts.path:
        raise CryptoPaperHostError("crypto_order_host_refused")
    return parts


def paper_order_url():
    """The only URL a crypto order may use. A drifted host constant fails closed."""
    configured = str(PAPER_API_HOST).strip().rstrip("/")
    if _is_live_host(configured):
        raise CryptoPaperHostError("live_trading_host_refused")
    if configured != PAPER_ORIGIN:
        raise CryptoPaperHostError("crypto_order_host_refused")
    url = PAPER_ORIGIN + ORDER_PATH
    assert_paper_crypto_order_url(url)
    return url


def _positive_decimal(value, code, *, precision=9):
    if isinstance(value, bool) or value is None or isinstance(value, float):
        raise CryptoPaperError(code)
    try:
        number = value if isinstance(value, Decimal) else Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError, ArithmeticError):
        raise CryptoPaperError(code) from None
    exponent = number.as_tuple().exponent
    if (not number.is_finite() or number <= 0 or not isinstance(exponent, int)
            or exponent < -precision or number > Decimal("1000000")):
        raise CryptoPaperError(code)
    return number


def _decimal_string(number):
    text = format(number, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _public_order(order):
    if not isinstance(order, dict):
        return {"accepted": order is not None}
    return {key: order[key] for key in _PUBLIC_ORDER_KEYS if key in order}


def _broker_error_detail(exc):
    """Expose an HTTP status/code and known messages without echoing provider text."""
    try:
        with exc:
            body = json.loads(exc.read(8192))
    except (AttributeError, OSError, ValueError, TypeError):
        body = None
    body = body if isinstance(body, dict) else {}
    raw = body.get("message")
    raw = raw.casefold() if isinstance(raw, str) else ""
    message = "Alpaca returned an HTTP error"
    for prefix, safe in (
        ("client_order_id must be unique", "client_order_id must be unique"),
        ("insufficient balance", "insufficient balance"),
        ("insufficient qty available", "insufficient qty available"),
        ("insufficient buying power", "insufficient buying power"),
        ("qty must be", "invalid order quantity"),
        ("order quantity", "invalid order quantity"),
        ("invalid time_in_force", "invalid time_in_force"),
        ("rate limit", "rate limit exceeded"),
    ):
        if raw.startswith(prefix):
            message = safe
            break
    code = body.get("code")
    detail = {"http_status": exc.code, "message": message}
    if type(code) is int and re.fullmatch(str(exc.code) + r"[0-9]{5}", str(code)):
        detail["broker_code"] = code
    return detail


def _journal_halted(journal):
    if journal is None:
        return False
    try:
        state = journal.kill_switch()
    except Exception:
        return True
    return not isinstance(state, dict) or state.get("enabled") is not False


class CryptoPaperClient:
    """Submit one Alpaca paper crypto order. Credentials stay off repr and results."""

    def __init__(self, config, *, transport=None, clock=None):
        self.config = config
        self._transport = transport or self._http
        self._opener = build_opener(_NoRedirect())
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        # Supplied by the loop from the broker-discovered universe and held book.
        self.allowed_pairs = None
        self.entry_pairs = None
        self.asset_metadata = None

    def __repr__(self):
        present = bool(getattr(self.config, "api_key", "") and getattr(self.config, "api_secret", ""))
        enabled = getattr(self.config, "crypto_paper_execution_enabled", False) is True
        return (f"CryptoPaperClient(credentials_configured={present}, "
                f"host={PAPER_HOST!r}, execution_enabled={enabled})")

    def __str__(self):
        return self.__repr__()

    def _execution_ready(self):
        if getattr(self.config, "crypto_paper_execution_enabled", False) is not True:
            raise CryptoPaperDisabled(
                "CRYPTO_PAPER_EXECUTION_ENABLED is false; crypto stays observation-only")
        if not hasattr(self.config, "paper_blockers"):
            raise CryptoPaperDisabled("crypto paper execution blocked: paper_lock_unavailable")
        blockers = list(self.config.paper_blockers())
        if blockers:
            raise CryptoPaperDisabled("crypto paper execution blocked: " + ",".join(blockers))

    def _headers(self):
        key = getattr(self.config, "api_key", "") or ""
        secret = getattr(self.config, "api_secret", "") or ""
        if not key or not secret:
            raise CryptoPaperDisabled("crypto paper execution blocked: paper_credentials_missing")
        return {
            "APCA-API-KEY-ID": key,
            "APCA-API-SECRET-KEY": secret,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _http(self, method, url, headers, payload):
        if method == "POST":
            assert_paper_crypto_order_url(url)
        elif method == "DELETE":
            # Only a single paper order cancel: https://paper-api.alpaca.markets/v2/orders/<uuid>.
            if not (url.startswith(PAPER_ORIGIN + ORDER_PATH + "/")
                    and _ORDER_ID.fullmatch(url[len(PAPER_ORIGIN + ORDER_PATH + "/"):])
                    and paper_order_url() == PAPER_ORIGIN + ORDER_PATH):
                raise CryptoPaperHostError("crypto_order_host_refused")
        elif method == "GET":
            base = paper_order_url().removesuffix(ORDER_PATH)
            origin = base + _LOOKUP_PATH
            if url != base + "/v2/account" and not (
                    url.startswith(base) and _ASSET_READ.fullmatch(url[len(base):])) and (
                    not url.startswith(origin) or not CLIENT_ID.fullmatch(url[len(origin):])):
                raise CryptoPaperHostError("crypto_order_host_refused")
        else:
            raise CryptoPaperError("crypto_order_method_refused")
        body = json.dumps(payload).encode() if payload is not None else None
        request = Request(url, data=body, headers=headers, method=method)
        with self._opener.open(request, timeout=12) as response:
            raw = response.read(1_000_001)
            if len(raw) > 1_000_000:
                raise ValueError("crypto_order_response_too_large")
            return json.loads(raw) if raw else None

    def _request(self, method, url, payload=None):
        headers = self._headers()
        failure = "crypto_order_submission_failed" if method == "POST" else "crypto_order_lookup_failed"
        try:
            response = self._transport(method, url, headers, payload)
        except HTTPError as exc:
            detail = _broker_error_detail(exc)
            if method == "GET" and exc.code == 404:
                return None
            rejected = (method == "POST" and detail["message"] != "client_order_id must be unique" and (
                exc.code in {401, 403, 429} or
                (exc.code in {400, 422} and detail["message"] != "Alpaca returned an HTTP error")
            ))
            raise CryptoPaperError(
                failure, detail=detail, outcome="rejected" if rejected else "uncertain"
            ) from None
        except CryptoPaperError:
            raise
        except (URLError, TimeoutError, OSError, ValueError, TypeError, RuntimeError) as exc:
            detail = {"error_class": type(exc).__name__}
            raise CryptoPaperError(failure, detail=detail, outcome="uncertain") from None
        if not isinstance(response, dict):
            raise CryptoPaperError(failure, outcome="uncertain")
        return _public_order(response)

    def cancel_order(self, order_id):
        """Cancel one resting paper crypto order by broker id (paper host only).

        Returns "requested" when Alpaca accepted the cancel, or "not_cancelable"
        (HTTP 404/422: already filled, canceled or unknown). Either way the
        caller must re-read the order by client id before trusting any state."""
        self._execution_ready()
        if not isinstance(order_id, str) or not _ORDER_ID.fullmatch(order_id):
            raise CryptoPaperError("invalid_broker_order_id")
        url = PAPER_ORIGIN + ORDER_PATH + "/" + order_id
        try:
            self._transport("DELETE", url, self._headers(), None)
        except HTTPError as exc:
            detail = _broker_error_detail(exc)
            if exc.code in {404, 422}:
                return "not_cancelable"
            raise CryptoPaperError("crypto_order_cancel_failed", detail=detail, outcome="uncertain") from None
        except CryptoPaperError:
            raise
        except (URLError, TimeoutError, OSError, ValueError, TypeError, RuntimeError) as exc:
            raise CryptoPaperError("crypto_order_cancel_failed", detail={"error_class": type(exc).__name__},
                                   outcome="uncertain") from None
        return "requested"

    def lookup_order(self, client_id):
        """Read one order for reconciliation through the exact paper endpoint."""
        self._execution_ready()
        if not isinstance(client_id, str) or not CLIENT_ID.fullmatch(client_id):
            raise CryptoPaperError("invalid_client_order_id")
        origin = paper_order_url().removesuffix(ORDER_PATH)
        return self._request("GET", origin + _LOOKUP_PATH + client_id)

    def _asset_get(self, kind, symbol, *, allow_missing=False):
        from .crypto_discovery import is_usd_crypto_pair

        if kind not in {"positions", "assets"} or not is_usd_crypto_pair(symbol):
            raise CryptoPaperError("crypto_broker_symbol_unverified")
        self._execution_ready()
        path = "/v2/" + kind + "/" + symbol.replace("/", "")
        origin = paper_order_url().removesuffix(ORDER_PATH)
        if origin != PAPER_ORIGIN or not _ASSET_READ.fullmatch(path):
            raise CryptoPaperHostError("crypto_order_host_refused")
        try:
            data = self._transport("GET", origin + path, self._headers(), None)
        except HTTPError as exc:
            if allow_missing and exc.code == 404:
                exc.close()
                return None
            detail = _broker_error_detail(exc)
            raise CryptoPaperError("crypto_broker_" + kind + "_unavailable", detail=detail) from None
        except (OSError, ValueError, TypeError, RuntimeError):
            raise CryptoPaperError("crypto_broker_" + kind + "_unavailable") from None
        if (not isinstance(data, dict) or data.get("asset_class", data.get("class")) != "crypto"
                or not isinstance(data.get("symbol"), str)
                or data["symbol"].replace("/", "") != symbol.replace("/", "")):
            raise CryptoPaperError("crypto_broker_" + kind + "_identity_unverified")
        return data

    def position(self, symbol, *, require_available=True):
        """Read a paper crypto position and distinguish HTTP 404 from unknown state."""
        result = self._asset_get("positions", symbol, allow_missing=True)
        if result is None:
            return None
        try:
            qty = Decimal(str(result["qty"]))
            available = Decimal(str(result["qty_available"])) if require_available else qty
            if (not qty.is_finite() or not available.is_finite() or not 0 <= available <= qty
                    or result.get("side", "long") != "long"):
                raise ValueError
        except (ArithmeticError, TypeError, ValueError, KeyError):
            raise CryptoPaperError("crypto_broker_quantity_unverified") from None
        return {"qty": qty, "qty_available": available}

    def quantity_rules(self, symbol):
        """Use the shared catalog when available; read immutable asset rules for old holdings."""
        metadata = self.asset_metadata(symbol) if callable(self.asset_metadata) else None
        if not isinstance(metadata, dict) or any(metadata.get(key) is None for key in (
                "min_order_size", "min_trade_increment")):
            metadata = self._asset_get("assets", symbol)
        if metadata.get("tradable") is False:
            raise CryptoPaperError("crypto_asset_not_tradable")
        return (_positive_decimal(metadata.get("min_order_size"), "crypto_minimum_unverified"),
                _positive_decimal(metadata.get("min_trade_increment"), "crypto_increment_unverified"))

    def _executable_sell(self, payload, qty, *, reserve=Decimal(0)):
        symbol = payload["symbol"]
        held = self.position(symbol)
        if held is None:
            raise CryptoPaperError("crypto_exit_broker_position_missing")
        minimum, step = self.quantity_rules(symbol)
        available = max(Decimal(0), held["qty_available"] - reserve)
        total = max(Decimal(0), held["qty"] - reserve)
        limit = round_qty_down(min(qty, available), step)
        if limit < minimum:
            # A temporary reservation is not a proven dust balance.
            if round_qty_down(min(qty, total), step) >= minimum or (reserve > 0 and qty >= minimum):
                raise CryptoPaperError("crypto_exit_balance_reserved")
            raise CryptoPaperError("crypto_exit_dust", detail={
                "broker_qty": _decimal_string(held["qty"]),
                "broker_qty_available": _decimal_string(held["qty_available"]),
                "min_order_size": _decimal_string(minimum), "min_trade_increment": _decimal_string(step),
            })
        payload["qty"] = _decimal_string(limit)
        return limit

    def _exit_only_position_cap(self, journal, symbol, qty):
        """A halted permit cannot authorize trades against a different paper account or lot."""
        try:
            binding = journal.event_by_key("observation:account-binding")["payload"]
            origin = paper_order_url().removesuffix(ORDER_PATH)
            account = self._transport("GET", origin + "/v2/account", self._headers(), None)
            if account.get("id") != binding["account_id"] or binding["environment"] != "paper":
                raise ValueError
            for event in reversed(journal.events(event_type="crypto_paper_position")):
                position = event.get("payload") or {}
                if position.get("pair") == symbol:
                    held = _positive_decimal(position.get("qty"), "crypto_exit_journal_position_unverified",
                                             precision=18)
                    return min(qty, held)
        except CryptoPaperError:
            raise
        except (KeyError, TypeError, ValueError, OSError, AttributeError):
            raise CryptoPaperError("crypto_exit_paper_account_unverified") from None
        raise CryptoPaperError("crypto_exit_journal_position_unverified")

    def account(self):
        """Authoritative paper equity and crypto cash buying power; GET only."""
        self._execution_ready()
        url = paper_order_url().removesuffix(ORDER_PATH) + "/v2/account"
        if url != PAPER_ORIGIN + "/v2/account":
            raise CryptoPaperHostError("crypto_order_host_refused")
        try:
            account = self._transport("GET", url, self._headers(), None)
            if not isinstance(account, dict):
                raise ValueError("invalid account")
            if (account.get("currency", "USD") != "USD"
                    or account.get("status", "ACTIVE") != "ACTIVE"
                    or any(account.get(key) is True for key in (
                        "trading_blocked", "account_blocked", "trade_suspended_by_user"))):
                raise ValueError("paper account cannot trade")
            equity = _positive_decimal(account.get("equity"), "invalid_crypto_account_equity")
            balances = [Decimal(str(account.get("buying_power")))]
            for key in ("non_marginable_buying_power", "cash"):
                if account.get(key) is not None:
                    balances.append(Decimal(str(account[key])))
            if any(not value.is_finite() or value < 0 for value in balances):
                raise ValueError("invalid paper buying power")
            return {"equity": equity, "buying_power": min(balances)}
        except CryptoPaperError:
            raise
        except (HTTPError, URLError, OSError, ValueError, TypeError, ArithmeticError):
            raise CryptoPaperError("crypto_paper_account_unavailable") from None

    def _observed_at(self):
        now = self.clock()
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise CryptoPaperError("crypto_clock_must_be_timezone_aware")
        return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _build(self, order):
        if not isinstance(order, dict):
            raise CryptoPaperError("invalid_crypto_order")
        if order.get("extended_hours") not in (None, False):
            raise CryptoPaperError("crypto_orders_do_not_use_extended_hours")
        symbol = str(order.get("symbol") or "").strip().upper()
        side = str(order.get("side") or "").strip().lower()
        if side not in {"buy", "sell"}:
            raise CryptoPaperError("invalid_crypto_side")
        from .crypto_discovery import is_usd_crypto_pair

        catalog = getattr(self.config, "crypto_uses_catalog", False)
        configured = tuple(getattr(self.config, "crypto_watchlist", ()) or ())
        roster = self.allowed_pairs if side == "sell" else self.entry_pairs
        watchlist = tuple(roster()) if callable(roster) else configured
        if not is_usd_crypto_pair(symbol) or (side == "buy" and not catalog and symbol not in CRYPTO_PAPER_PAIRS):
            raise CryptoPaperError("crypto_symbol_not_approved")
        if symbol not in watchlist:
            raise CryptoPaperError("crypto_symbol_not_in_watchlist")
        qty = _positive_decimal(order.get("qty"), "invalid_crypto_qty", precision=18 if side == "sell" else 9)
        if catalog and side == "buy":
            metadata = self.asset_metadata(symbol) if callable(self.asset_metadata) else None
            if not isinstance(metadata, dict):
                raise CryptoPaperError("crypto_asset_not_available")
            minimum, step = metadata.get("min_order_size"), metadata.get("min_trade_increment")
            if minimum is not None and qty < Decimal(str(minimum)):
                raise CryptoPaperError("below_min_order_size")
            if step is not None and qty % Decimal(str(step)):
                raise CryptoPaperError("invalid_crypto_qty_increment")
        order_type = str(order.get("type") or "limit").strip().lower()
        tif = str(order.get("time_in_force") or "").strip().lower()
        if order_type == "market":
            if tif not in {"", "ioc"}:
                raise CryptoPaperError("crypto_market_orders_require_ioc")
            tif = "ioc"
            price = _positive_decimal(order.get("price") or order.get("limit_price"), "invalid_crypto_price")
            payload = {
                "symbol": symbol, "qty": _decimal_string(qty), "side": side,
                "type": "market", "time_in_force": tif,
            }
        elif order_type == "limit":
            if tif not in {"", "gtc", "ioc"}:
                raise CryptoPaperError("crypto_time_in_force_must_be_gtc_or_ioc")
            tif = tif or "gtc"
            price = _positive_decimal(order.get("limit_price") or order.get("price"), "invalid_crypto_price")
            payload = {
                "symbol": symbol, "qty": _decimal_string(qty), "side": side,
                "type": "limit", "time_in_force": tif, "limit_price": _decimal_string(price),
            }
        else:
            raise CryptoPaperError("unsupported_crypto_order_type")
        client_id = order.get("client_order_id")
        if not isinstance(client_id, str) or CLIENT_ID.fullmatch(client_id) is None:
            raise CryptoPaperError("invalid_client_order_id")
        payload["client_order_id"] = client_id
        stop = order.get("stop_price")
        stop_price = None if stop is None or stop == "" else _positive_decimal(stop, "invalid_crypto_stop")
        return payload, price, qty, stop_price

    def _risk_config(self):
        overrides = getattr(self.config, "risk_overrides", None) or {}
        if not isinstance(overrides, dict):
            raise CryptoPaperError("paper_risk_rejected:invalid_numeric_state")
        try:
            return RiskConfig(**overrides)
        except (TypeError, ValueError, ArithmeticError):
            raise CryptoPaperError("paper_risk_rejected:invalid_numeric_state") from None

    def _tighten(self, limits, risk_cfg, symbol):
        limits = limits or RiskLimits(feed=CRYPTO_PAPER_FEED)
        if getattr(limits, "feed", None) != CRYPTO_PAPER_FEED:
            raise CryptoPaperError("crypto_orders_require_paper_crypto_feed")
        try:
            return RiskLimits(
                max_order_notional=min(Decimal(limits.max_order_notional), risk_cfg.max_notional, Decimal("1000")),
                max_total_exposure=min(Decimal(limits.max_total_exposure), risk_cfg.max_notional, Decimal("1000")),
                max_daily_loss=min(Decimal(limits.max_daily_loss), risk_cfg.max_daily_loss, Decimal("75")),
                max_open_positions=min(limits.max_open_positions, 3),
                max_feed_age_ms=limits.max_feed_age_ms,
                feed=CRYPTO_PAPER_FEED,
                ranked_crypto_pair=symbol if getattr(self.config, "crypto_uses_catalog", False) else None,
            )
        except (InvalidOperation, TypeError, ValueError, ArithmeticError):
            raise CryptoPaperError("paper_risk_rejected:invalid_numeric_state") from None

    def _pre_kill(self, risk_state, risk_manager, journal, *, protective=False):
        from .resume import crypto_exits_permitted

        exit_authority = protective and crypto_exits_permitted(journal)
        if not isinstance(risk_state, RiskState) or (risk_state.kill_switch is not False and not exit_authority):
            raise CryptoPaperError("paper_risk_rejected:kill_switch_or_invalid_state")
        if risk_manager is not None and getattr(risk_manager, "locked", None) is not False:
            raise CryptoPaperError("paper_risk_rejected:kill_switch_or_invalid_state")
        if _journal_halted(journal) and not exit_authority:
            raise CryptoPaperError("paper_risk_rejected:kill_switch_or_invalid_state")

    def _check_current_quote(self, context):
        stamp = (context or {}).get("quote_at")
        if stamp is None:  # Low-level caller supplied a risk-screened quote age.
            return
        try:
            source_at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            now = self.clock()
            if source_at.utcoffset() is None or now.utcoffset() is None or not (
                    0 <= (now - source_at).total_seconds() <= self.config.crypto_max_quote_age_seconds):
                raise ValueError
        except (AttributeError, TypeError, ValueError):
            raise CryptoPaperError("stale_quote") from None

    def _practice(self):
        return getattr(self.config, "paper_practice", False) is True

    def _enforce(self, payload, price, qty, stop_price, risk_state, limits, risk_manager, journal):
        self._pre_kill(risk_state, risk_manager, journal)
        if self._practice():
            # Paper continuous practice: operator kill switch (above) and the
            # broker's own buying-power rule only. No automatic risk gates.
            if payload["side"] == "buy" and qty * price > self.account()["buying_power"]:
                raise CryptoPaperError("paper_risk_rejected:buying_power")
            return
        risk_cfg = self._risk_config()
        catalog = getattr(self.config, "crypto_uses_catalog", False)
        if catalog:
            account = self.account()
            if qty * price > account["buying_power"]:
                raise CryptoPaperError("paper_risk_rejected:buying_power")
        if not catalog and qty > Decimal(risk_cfg.max_shares):
            raise CryptoPaperError("paper_risk_rejected:max_shares")
        screen = PaperIntent(payload["symbol"], qty, price, payload["client_order_id"])
        limits = self._tighten(limits, risk_cfg, payload["symbol"])
        approved, reason = check_paper_intent(screen, risk_state, limits)
        if not approved:
            raise CryptoPaperError("paper_risk_rejected:" + reason)
        if payload["side"] == "buy":
            stop = stop_price or net_stop_bid(price)
            budget = min(risk_cfg.per_trade_risk, Decimal("25"),
                         limits.max_daily_loss + min(risk_state.realized_daily_pnl, Decimal(0)))
            per_unit = planned_unit_loss(price, stop)
            if not 0 < stop < price or per_unit <= 0 or qty * per_unit > budget:
                raise CryptoPaperError("paper_risk_rejected:per_trade_risk")

    def submit_order(self, order=None, *, risk_state, limits=None, journal=None,
                     run_id="crypto-paper", risk_manager=None, protective=False, context=None):
        """Place one paper crypto order. The URL is not caller-selectable.

        `protective=True` is a sell of a position this loop already holds. It
        requires the paper lock, the paper host and either a clear kill switch
        or the account-bound permit for a recognized protective reduction.
        """
        return self.submit_to(
            paper_order_url(), order, risk_state=risk_state, limits=limits, journal=journal,
            run_id=run_id, risk_manager=risk_manager, protective=protective, context=context,
        )

    def submit_to(self, url, order=None, *, risk_state, limits=None, journal=None,
                  run_id="crypto-paper", risk_manager=None, protective=False, context=None):
        """Same as submit_order, but a non-paper URL is refused before any other work."""
        assert_paper_crypto_order_url(url)
        if url != paper_order_url():
            raise CryptoPaperHostError("crypto_order_host_refused")
        self._execution_ready()
        payload, price, qty, stop_price = self._build(order)
        restriction = recovered_inventory(journal).get(payload["symbol"])
        permitted_exit = protective and (context or {}).get("reason") in PROTECTIVE_REASONS
        halted_at_sell = False
        if protective:
            if payload.get("side") != "sell":
                raise CryptoPaperError("protective_exit_must_be_a_sell")
            self._pre_kill(risk_state, risk_manager, journal, protective=permitted_exit)
        else:
            self._enforce(payload, price, qty, stop_price, risk_state, limits, risk_manager, journal)
        if restriction is not None and not self._practice() and (
                payload["side"] == "buy" or restriction[0] in SELL_REVIEW_STATUSES):
            raise CryptoPaperError("crypto_inventory_review_required")
        if payload["side"] == "sell":
            halted_at_sell = _journal_halted(journal)
            if permitted_exit and halted_at_sell:
                qty = self._exit_only_position_cap(journal, payload["symbol"], qty)
            self._executable_sell(payload, qty, reserve=restriction[1] if restriction is not None else Decimal(0))
        if journal is not None:
            client_id = payload["client_order_id"]
            key = "crypto-paper-request:" + client_id
            if journal.event_by_key(key):
                if journal.event_by_key("crypto-paper-ack:" + client_id):
                    raise CryptoPaperError("crypto_order_already_requested")
                raise CryptoPaperError("crypto_order_reconciliation_required", outcome="uncertain")
            try:
                journal.append(run_id, "crypto_paper_order_requested", {
                    "request": payload, "observed_at": self._observed_at(),
                    "claim": uuid4().hex,
                    "context": context or {},
                }, key=key)
            except IdempotencyConflict:
                raise CryptoPaperError("crypto_order_reconciliation_required", outcome="uncertain") from None
        try:
            self._pre_kill(risk_state, risk_manager, journal, protective=permitted_exit)
            if permitted_exit and not halted_at_sell and _journal_halted(journal):
                qty = Decimal(payload["qty"])
                if qty > self._exit_only_position_cap(journal, payload["symbol"], qty):
                    raise CryptoPaperError("crypto_exit_journal_position_unverified")
            if not self._practice():
                self._check_current_quote(context)
        except CryptoPaperError as exc:
            if journal is not None:
                journal.append(run_id, "crypto_paper_order_not_sent", {
                    "client_order_id": payload["client_order_id"],
                    "reason": "stale_quote" if str(exc) == "stale_quote" else "kill_switch",
                }, key="crypto-paper-not-sent:" + payload["client_order_id"])
            raise
        try:
            public = self._request("POST", url, payload)
        except CryptoPaperError as exc:
            exc.order_request = dict(payload)
            if journal is not None:
                status = "rejected" if exc.outcome == "rejected" else "uncertain"
                journal.append(run_id, "crypto_paper_order_" + status, {
                    "client_order_id": payload["client_order_id"], "error": exc.detail,
                }, key="crypto-paper-" + status + ":" + payload["client_order_id"])
            if exc.outcome is None:
                exc.outcome = "uncertain"
            raise
        if journal is not None:
            journal.append(run_id, "crypto_paper_order_acknowledged", {
                "client_order_id": payload["client_order_id"], "order": public,
            }, key="crypto-paper-ack:" + payload["client_order_id"])
        return {
            "environment": "paper",
            "host": PAPER_HOST,
            "live_execution_supported": False,
            "request": payload,
            "order": public,
        }
