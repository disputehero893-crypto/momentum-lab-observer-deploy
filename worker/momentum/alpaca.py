"""Alpaca paper-only HTTP adapter. No configurable execution host or redirects."""
from datetime import datetime, timezone
from decimal import Decimal
from hashlib import sha256
import json
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, HTTPRedirectHandler, build_opener

from .config import PAPER_API_HOST, DATA_API_HOST, SYMBOL
from .journal import utc_now
from .presets import APPROVED_PAPER_PROFILES
from .risk import RiskConfig

class PaperDisabled(RuntimeError):
    pass


def assert_paper_broker_url(url):
    """Accept only Alpaca's paper trading origin. Live and every other host are refused.

    There is no setting that selects a live trading URL. ``PAPER_API_HOST`` is the
    only trading origin this process can call.
    """
    if type(url) is not str:
        raise PaperDisabled("broker_url_not_paper_endpoint")
    normalized = url.strip().rstrip("/")
    parsed = urlsplit(normalized)
    host = (parsed.hostname or "").lower()
    if host == "api.alpaca.markets" or normalized.startswith("https://api.alpaca.markets"):
        raise PaperDisabled("live_broker_url_refused")
    if (parsed.scheme != "https" or host != "paper-api.alpaca.markets"
            or parsed.port not in (None, 443) or parsed.path not in ("", "/")
            or parsed.query or parsed.fragment or parsed.username or parsed.password
            or normalized != PAPER_API_HOST):
        raise PaperDisabled("broker_url_not_paper_endpoint")
    return PAPER_API_HOST


def fill_report(order):
    """Copy broker fill fields without turning a missing amount into zero."""
    if not isinstance(order, dict):
        return {"filled_qty": None, "filled_avg_price": None}

    def amount(key):
        if key not in order:
            return None
        value = order.get(key)
        if value is None or value == "":
            return None
        try:
            number = Decimal(str(value))
        except (ValueError, TypeError, ArithmeticError):
            return None
        if not number.is_finite():
            return None
        return format(number, "f")

    return {"filled_qty": amount("filled_qty"), "filled_avg_price": amount("filled_avg_price")}

class BrokerError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status

class AmbiguousSubmission(BrokerError):
    pass

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise BrokerError("HTTP redirects are not allowed for credential-bearing requests", code)

def decimal_string(value):
    number = Decimal(str(value))
    if not number.is_finite():
        raise ValueError("Price must be finite")
    return format(number, "f")

def parse_time(value):
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Timestamp must include its time zone")
    return parsed.astimezone(timezone.utc)


def standing_quote_tolerance(config):
    """IEX standing-quote tolerance for the day-trade (movers) path, else None.

    Reuses the reviewed IEX sparseness limit stock_max_trade_age_seconds (the
    stale_trade cutoff); no new setting and no config-hash change."""
    tolerance = getattr(config, "stock_max_trade_age_seconds", None)
    if getattr(config, "data_feed", None) != "iex" or type(tolerance) not in (int, float):
        return None
    return float(tolerance) if 0 < tolerance <= 60 else None


def quote_feed_age(quote, now, *, standing_tolerance=None):
    """Seconds of feed age to compare with the quote age limit; -1.0 when invalid.

    Strict rule: the older of the quote's source timestamp and its receipt time.
    IEX publishes a quote only when its top of book changes, so on the free IEX
    feed the source timestamp is the time of the last change, not of the read.
    When standing_tolerance is given, an IEX quote with a valid two-sided book
    (0 < bid <= ask) whose last change is at most that many seconds old is a
    standing quote: its age is the receipt age (how long ago the snapshot was
    read). Missing, one-sided, crossed, future-dated or older quotes keep the
    strict rule, so a genuinely stale or invalid quote still fails.
    """
    source_age = (now - parse_time(quote["timestamp"])).total_seconds()
    receipt_age = (now - parse_time(quote["received_at"])).total_seconds()
    if source_age < 0 or receipt_age < 0:
        return -1.0
    if standing_tolerance is not None and quote.get("feed") == "iex" and source_age <= standing_tolerance:
        try:
            bid, ask = Decimal(str(quote["bid"])), Decimal(str(quote["ask"]))
        except (ArithmeticError, ValueError, TypeError, KeyError):
            bid = ask = Decimal("0")
        if bid.is_finite() and ask.is_finite() and 0 < bid <= ask:
            return receipt_age
    return max(source_age, receipt_age)


def _bars_json(body):
    """Preserve numeric literals only on the stock-bars observation route."""
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError
            result[key] = value
        return result
    def no_constant(_value):
        raise ValueError
    try:
        return json.loads(body, parse_float=Decimal, parse_constant=no_constant, object_pairs_hook=unique)
    except (ValueError, TypeError, UnicodeError, ArithmeticError, RecursionError):
        raise BrokerError("Alpaca returned invalid stock bars JSON") from None


class PaperClient:
    def __init__(self, config, *, transport=None, clock=None):
        self.config = config
        self._transport = transport or self._http
        self._opener = build_opener(NoRedirect())
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def _enabled(self):
        if self.config.mode != "paper" or not self.config.paper_enabled:
            raise PaperDisabled("Paper API requires MOMENTUM_MODE=paper and PAPER_TRADING_ENABLED=true")
        if not self.config.api_key or not self.config.api_secret:
            raise PaperDisabled("Paper API credentials are missing")

    def _http(self, method, url, headers, payload):
        request = Request(url, data=json.dumps(payload).encode() if payload is not None else None,
                          headers=headers, method=method)
        try:
            with self._opener.open(request, timeout=12) as response:
                # Read one byte past the limit so a valid-looking truncated
                # prefix is never accepted as a complete broker response.
                body = response.read(8_000_001)
                if len(body) > 8_000_000:
                    raise BrokerError("Alpaca response exceeded the payload limit")
                if body and method == "GET" and urlsplit(url).path == "/v2/stocks/bars":
                    return _bars_json(body)
                return json.loads(body) if body else None
        except HTTPError as exc:
            # Do not echo response bodies, credentials, query strings or headers into logs.
            raise BrokerError(f"Alpaca HTTP {exc.code}", exc.code) from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise BrokerError("Alpaca connection failed or timed out") from exc
        except json.JSONDecodeError as exc:
            raise BrokerError("Alpaca returned invalid JSON") from exc
        except UnicodeDecodeError as exc:
            raise BrokerError("Alpaca returned invalid text encoding") from exc

    def _request(self, method, path, *, params=None, payload=None, data=False):
        self._enabled()
        if not isinstance(path, str) or not path.startswith("/v2/") or "://" in path or "#" in path or "?" in path:
            raise BrokerError("Only fixed /v2/ API paths are allowed")
        if ".." in path or "\\" in path:
            raise BrokerError("Invalid API path")
        if data and method != "GET":
            raise BrokerError("Market-data adapter is read-only")
        if path.startswith("/v2/account/activities"):
            # The ledger always uses the unfiltered route. Recovery separately
            # uses the fixed FILL route and checks pair membership locally.
            from .activities import activity_request_params
            if (path not in {"/v2/account/activities", "/v2/account/activities/FILL"}
                    or method != "GET" or data or payload is not None):
                raise BrokerError("Only the fixed read-only account activities route is allowed")
            try:
                allowed = {"after", "until", "direction", "page_size", "page_token"}
                if not isinstance(params, dict) or set(params) - allowed or params.get("direction") != "asc":
                    raise ValueError
                checked = activity_request_params(after=params.get("after"), until=params.get("until"),
                                                  page_size=params.get("page_size"),
                                                  page_token=params.get("page_token"))
            except (TypeError, ValueError, OverflowError):
                raise BrokerError("Invalid account activities query") from None
            params = checked
        if data:
            host = DATA_API_HOST
        else:
            host = PAPER_API_HOST
            # https trading origins must be exactly the paper endpoint. A non-https
            # tamper still falls through to the host lock below.
            if urlsplit(str(host)).scheme == "https":
                host = assert_paper_broker_url(host)
        if method == "PATCH" and (data or not re.fullmatch(r"/v2/orders/[A-Za-z0-9-]{1,80}", path)):
            raise BrokerError("Only a paper order replace may use PATCH")
        url = host + path + ("?" + urlencode(params) if params else "")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != urlsplit(host).netloc:
            raise BrokerError("API host lock rejected request")
        if not data and parsed.hostname != "paper-api.alpaca.markets":
            raise PaperDisabled("live_broker_url_refused")
        if method not in ({"GET"} if data else {"GET", "POST", "DELETE", "PATCH"}):
            raise BrokerError("Unsupported paper API method")
        headers = {"APCA-API-KEY-ID": self.config.api_key,
                   "APCA-API-SECRET-KEY": self.config.api_secret,
                   "Accept": "application/json", "Content-Type": "application/json",
                   "User-Agent": "momentum-lab-paper/0.1.0"}
        return self._transport(method, url, headers, payload)

    def account(self):
        return self._request("GET", "/v2/account")

    def positions(self):
        return self._request("GET", "/v2/positions")

    def stock_asset(self, symbol):
        """GET one US-equity asset (tradable/status) from the paper host."""
        if not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol):
            raise ValueError("Invalid symbol")
        return self._request("GET", "/v2/assets/" + symbol)

    def crypto_assets(self):
        return self._request("GET", "/v2/assets", params={"asset_class": "crypto", "status": "active"})

    def activity_page(self, *, after, until, page_token=None, page_size=100):
        """One bounded GET page; callers must use the importer for coverage.

        Alpaca's bounds refer to creation time, not a fill's execution time or
        a fee's reported activity/settlement date. All activity types are
        requested so unsupported financial events cannot disappear in a filter.
        """
        from .activities import activity_request_params, validate_activity_page
        params = activity_request_params(after=after, until=until,
                                         page_token=page_token, page_size=page_size)
        page = self._request("GET", "/v2/account/activities", params=params)
        return validate_activity_page(page, page_size=page_size)

    def historical_crypto_fill_page(self, *, after, until, page_token=None):
        """Read a fixed FILL page for recovery, independently of the ledger importer."""
        from .activities import activity_request_params, validate_activity_page
        params = activity_request_params(after=after, until=until, page_token=page_token)
        return validate_activity_page(self._request("GET", "/v2/account/activities/FILL", params=params))

    def historical_crypto_order_page(self, pair, *, after=None, until=None, after_order_id=None):
        """Read all-status paper crypto orders, omitting the symbol filter for a control scan."""
        if pair is not None and (not isinstance(pair, str) or not re.fullmatch(r"[A-Z0-9]{2,16}/USD", pair)):
            raise ValueError("Validated USD crypto pair required")
        params = {"status": "all", "asset_class": "crypto", "limit": 500, "direction": "asc"}
        if pair is not None:
            # The paper order-history filter matches the slash-form crypto pair.
            params["symbols"] = pair
        if after_order_id is not None:
            if (after is not None or until is not None or not isinstance(after_order_id, str)
                    or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", after_order_id)):
                raise ValueError("Invalid recovery order cursor")
            params["after_order_id"] = after_order_id
        else:
            from .activities import activity_request_params
            bounds = activity_request_params(after=after, until=until)
            params.update(after=bounds["after"], until=bounds["until"])
        rows = self._request("GET", "/v2/orders", params=params)
        if not isinstance(rows, list) or len(rows) > 500 or not all(isinstance(row, dict) for row in rows):
            raise BrokerError("Invalid historical paper orders response")
        return rows

    def open_orders(self):
        orders = self._request("GET", "/v2/orders", params={"status": "open", "limit": 500, "direction": "asc"})
        if len(orders) >= 500:
            raise BrokerError("Open-order response at limit; complete reconciliation is required")
        return orders

    def order_by_client_id(self, client_id, *, require_object=False):
        try:
            order = self._request("GET", "/v2/orders:by_client_order_id", params={"client_order_id": client_id})
        except BrokerError as exc:
            if exc.status == 404:
                return None
            raise
        if require_object and not isinstance(order, dict):
            raise BrokerError("Order lookup did not return a valid object")
        return order

    def activity_order_identity(self, order_id):
        """Read immutable order identity for an ambiguous Alpaca activity symbol."""
        if not isinstance(order_id, str) or not re.fullmatch(r"[0-9a-fA-F-]{36}", order_id):
            return None
        cache = getattr(self, "_activity_order_identities", None)
        if cache is None:
            self._activity_order_identities = cache = {}
        if order_id not in cache:
            order = self._request("GET", "/v2/orders/" + order_id)
            if not isinstance(order, dict) or order.get("id") != order_id:
                return None
            if len(cache) >= 10000:
                cache.pop(next(iter(cache)))
            cache[order_id] = {key: order.get(key) for key in ("id", "asset_class", "symbol", "side")}
        return cache[order_id].copy()

    def calendar(self, start, end):
        return self._request("GET", "/v2/calendar", params={"start": start, "end": end})

    def snapshots(self, symbols):
        if not symbols or any(not SYMBOL.fullmatch(s) for s in symbols):
            raise ValueError("A validated equity watchlist is required")
        return self._request("GET", "/v2/stocks/snapshots",
                             params={"symbols": ",".join(symbols), "feed": self.config.data_feed}, data=True)

    def observation_bars(self, symbols, *, timeframe, start, end):
        """One bounded raw observation page; the collector rejects partial pages.

        Symbol mapping is disabled explicitly. This method never follows a page
        token or infers coverage from a successful request.
        """
        from .activities import timestamp_parts
        if (not isinstance(symbols, (list, tuple)) or not 1 <= len(symbols) <= 10
                or any(not isinstance(symbol, str) or not SYMBOL.fullmatch(symbol) for symbol in symbols)
                or len(set(symbols)) != len(symbols) or not isinstance(timeframe, str)
                or timeframe not in {"1Min", "1Day"}):
            raise ValueError("Invalid bounded bar observation request")
        start_stamp, start_ns = timestamp_parts(start)
        end_stamp, end_ns = timestamp_parts(end)
        maximum = (600 if timeframe == "1Min" else 26 * 3600) * 1_000_000_000
        if not 0 <= end_ns - start_ns <= maximum:
            raise ValueError("Bar observation request exceeds its bounded window")
        return self._request("GET", "/v2/stocks/bars", params={
            "symbols": ",".join(symbols), "timeframe": timeframe, "start": start_stamp, "end": end_stamp,
            "limit": 1000, "adjustment": "raw", "feed": self.config.data_feed, "sort": "asc",
            "asof": "-", "currency": "USD"}, data=True)

    def bars(self, symbol, start, end):
        if not SYMBOL.fullmatch(symbol):
            raise ValueError("Invalid symbol")
        result = []
        token = None
        seen = set()
        for _ in range(50):
            params = {"symbols": symbol, "timeframe": "1Min", "start": start, "end": end,
                      "limit": 10000, "adjustment": "raw", "feed": self.config.data_feed, "sort": "asc"}
            if token:
                params["page_token"] = token
            page = self._request("GET", "/v2/stocks/bars", params=params, data=True)
            result.extend(page.get("bars", {}).get(symbol, []))
            token = page.get("next_page_token")
            if not token:
                return result
            if token in seen:
                raise BrokerError("Repeated historical-data pagination token")
            seen.add(token)
        raise BrokerError("Historical-data page cap reached; no incomplete baseline is accepted")

    @staticmethod
    def client_order_id(intent):
        # Stable across restarts/instances: never contains the local run ID.
        setup = str(intent.get("setup_id", ""))
        if not setup:
            raise ValueError("Every paper order needs a stable setup_id")
        identity = "|".join([intent["symbol"], intent["side"], setup, str(intent.get("exit_generation", "0"))])
        return "mlab_" + sha256(identity.encode()).hexdigest()[:36]

    def _submission_freshness(self, intent, quote, *, day_trade=False):
        """Recheck time-sensitive evidence after potentially blocking guards."""
        now = self.clock()
        age = quote_feed_age(quote, now,
                             standing_tolerance=standing_quote_tolerance(self.config) if day_trade else None)
        if age < 0 or age > self.config.quote_max_age_seconds:
            raise PaperDisabled("Quote stale before order submission")
        intent_age = (now - parse_time(intent["observed_at"])).total_seconds()
        if not 0 <= intent_age <= 2:
            raise PaperDisabled("Intention stale before order submission")
        if intent["side"] == "buy":
            risk_age = (now - parse_time(intent["risk_checked_at"])).total_seconds()
            if (not 0 <= risk_age <= 2
                    or intent.get("paper_only") is not True or intent.get("live_enabled") is not False):
                raise PaperDisabled("A fresh paper risk approval is required")

    def _require_equity_buy_authority(self, journal):
        from .day_trade_core import SessionClock, local

        if journal.kill_switch().get("enabled") is not False:
            raise PaperDisabled("New paper equity buys are durably halted")
        now = self.clock()
        if not SessionClock.for_day(local(now).date()).entries_allowed(now):
            raise PaperDisabled("New paper equity buys are outside the stock session cutoff")

    def _require_equity_buy_budget(self, qty, price, stop_price, risk, *, day_trade):
        if qty * price > risk.effective_order_notional:
            raise PaperDisabled("Paper equity notional cap exceeded")
        try:
            stop = Decimal(str(stop_price))
            if not stop.is_finite() or not 0 < stop < price:
                raise ValueError("invalid protective stop")
        except (ArithmeticError, ValueError, TypeError):
            raise PaperDisabled("A valid protective stop is required for an equity buy") from None
        allowance = risk.execution_allowance_per_share
        if day_trade:
            from .day_trade_core import cost_allowance
            allowance = cost_allowance(price, global_allowance=allowance)
        if qty * (price - stop + allowance) > risk.effective_trade_risk:
            raise PaperDisabled("Paper equity planned risk cap exceeded")

    def _require_empty_equity_slot(self, journal):
        """Screen account-wide paper equity exposure for both entry paths."""
        from .day_trade_session import TERMINAL, is_crypto_row

        # Resolve earlier unconfirmed buy attempts from either scope
        # before trusting broker lists that may not reflect that POST yet.
        for prefix in ("paper", "day_trade"):
            for event in journal.events(event_type=prefix + "_order_requested"):
                payload = event["payload"]
                intent = payload.get("intent") or {}
                client_id = payload.get("client_order_id")
                if intent.get("side") == "sell":
                    continue
                if intent.get("side") != "buy" or not client_id:
                    raise PaperDisabled("Paper equity exposure could not be verified")
                if any(journal.event_by_key(key + client_id) for key in
                       ("ack:", "not-sent:", prefix + "_order_rejected:")):
                    continue
                found = self.order_by_client_id(client_id)
                if (not isinstance(found, dict) or found.get("client_order_id") != client_id
                        or found.get("symbol") != intent.get("symbol") or found.get("side") != "buy"
                        or found.get("status") not in TERMINAL):
                    raise PaperDisabled("An earlier paper equity buy is unresolved")

        # An opening buy that fills between these reads is seen in the order
        # list first or in the positions list second.
        for rows, are_orders in ((self.open_orders, True), (self.positions, False)):
            snapshot = rows()
            if not isinstance(snapshot, list):
                raise PaperDisabled("Paper equity exposure could not be verified")
            for row in snapshot:
                if not isinstance(row, dict) or not isinstance(row.get("symbol"), str) or not row["symbol"]:
                    raise PaperDisabled("Paper equity exposure could not be verified")
                if is_crypto_row(row):
                    continue
                if are_orders:
                    if row.get("side") == "sell":
                        continue
                    if row.get("side") != "buy":
                        raise PaperDisabled("Paper equity exposure could not be verified")
                else:
                    try:
                        quantity = Decimal(str(row.get("qty")))
                    except ArithmeticError:
                        raise PaperDisabled("Paper equity exposure could not be verified") from None
                    if not quantity.is_finite():
                        raise PaperDisabled("Paper equity exposure could not be verified")
                    if quantity == 0:
                        continue
                raise PaperDisabled("Paper equity slot is already occupied")

    def submit(self, intent, journal, run_id, *, quote, guard, scope=None):
        """Persist before POST; recover by ID, never blindly repeat an ambiguous POST.

        ``scope`` (a ``day_trade_session.DayTradeScope``) is the separate
        day-trade equity session: its own profile and config id, symbols
        OUTSIDE the large-cap watchlist (never crypto), regular-session limit
        orders, and its own journal event types so the large-cap session never
        counts these orders as its own. Same paper host and the same
        ``paper_blockers()``/risk-config checks either way.
        """
        self._enabled()
        blockers = self.config.paper_blockers()
        if blockers:
            raise PaperDisabled("Paper execution is blocked: " + ", ".join(blockers))
        from .strategy import load_strategy
        if intent.get("mode") != "paper" or intent.get("profile") not in APPROVED_PAPER_PROFILES:
            raise PaperDisabled("Unapproved intention environment or profile")
        if scope is None:
            strategy = load_strategy(self.config.strategy_overrides)
            if intent.get("config_id") != strategy.config_id:
                raise PaperDisabled("Strategy configuration changed since the intention")
        elif intent.get("profile") != scope.profile or intent.get("config_id") != scope.config_id \
                or self.config.day_trade_profile != scope.profile:
            raise PaperDisabled("Day-trade profile or configuration changed since the intention")
        if intent.get("side") == "buy":
            if scope is None and not self.config.large_cap_entries_enabled:
                raise PaperDisabled("Large-cap paper entries are disabled")
            risk = (RiskConfig.for_stock_strategy(strategy, self.config.risk_overrides) if scope is None
                    else RiskConfig(**self.config.risk_overrides))
            if intent.get("risk_config_id") != risk.config_id:
                raise PaperDisabled("Entry is missing a current risk approval")
        symbol = intent.get("symbol", "")
        if not SYMBOL.fullmatch(symbol) or intent.get("side") not in {"buy", "sell"}:
            raise ValueError("Only long-equity buy/sell intents are supported")
        if scope is None and symbol not in self.config.watchlist:
            raise PaperDisabled("Symbol is outside the reviewed watchlist")
        if scope is not None and not scope.allows(symbol):
            raise PaperDisabled("Symbol belongs to another paper session")
        if intent.get("feed") != self.config.data_feed or quote.get("feed") != self.config.data_feed:
            raise PaperDisabled("Synthetic or mismatched feeds cannot reach the paper execution adapter")
        if quote.get("symbol", symbol) != symbol:
            raise PaperDisabled("Quote symbol does not match the order")
        qty = Decimal(str(intent.get("qty", "0")))
        if not qty.is_finite() or qty <= 0 or qty != qty.to_integral_value():
            raise ValueError("Paper qty must be a positive whole-share amount")
        price = Decimal(str(intent.get("entry_limit", intent.get("limit_price", "0"))))
        if not price.is_finite() or price <= 0:
            raise ValueError("Paper limit price must be positive and finite")
        increment = Decimal("0.01") if price >= 1 else Decimal("0.0001")
        if price != price.quantize(increment):
            raise ValueError("Limit price violates Alpaca equity tick precision")
        client_id = self.client_order_id(intent)
        payload = {"symbol": symbol, "qty": str(int(qty)), "side": intent["side"], "type": "limit",
                   "time_in_force": "day", "limit_price": decimal_string(price),
                   "extended_hours": True if scope is None else False, "client_order_id": client_id}
        if (scope is None and intent["side"] == "buy" and getattr(strategy, "is_momentum_v2", False)
                and intent.get("time_in_force") == "ioc"):
            # Stocks Liquid Momentum V2: marketable limit IOC, regular session only.
            payload["time_in_force"], payload["extended_hours"] = "ioc", False
        ev = (scope.event_prefix if scope is not None else "paper") + "_order_"
        key = "paper-request:" + client_id
        prior = journal.event_by_key(key)
        existing = self.order_by_client_id(client_id)
        if existing is not None:
            journal.append(run_id, ev + "recovered", {"client_order_id": client_id, "order": existing},
                           key="recovered:" + run_id + ":" + client_id + ":" + sha256(json.dumps(existing, sort_keys=True).encode()).hexdigest()[:16])
            return existing
        if prior:
            # A definitive rejection/not-sent event can be inspected, but this setup still does not retry automatically.
            raise AmbiguousSubmission("Previously attempted order not found; automatic resubmission blocked")
        guard()
        self._submission_freshness(intent, quote, day_trade=scope is not None)
        if intent["side"] == "buy":
            self._require_equity_buy_authority(journal)
            self._require_equity_buy_budget(qty, price, intent.get("stop_price"), risk, day_trade=scope is not None)
            self._require_empty_equity_slot(journal)
        journal.append(run_id, ev + "requested", {"client_order_id": client_id, "intent": intent, "request": payload},
                       key=key)
        # Recheck the locally durable kill switch immediately before the external request.
        try:
            guard()
            self._submission_freshness(intent, quote, day_trade=scope is not None)
            if intent["side"] == "buy":
                self._require_equity_buy_authority(journal)
        except Exception:
            journal.append(run_id, ev + "not_sent", {"client_order_id": client_id, "reason": "execution_gate_changed"},
                           key="not-sent:" + client_id)
            raise
        try:
            order = self._request("POST", "/v2/orders", payload=payload)
        except BrokerError as exc:
            definite = exc.status is not None and 400 <= exc.status < 500 and exc.status not in {408, 409, 429}
            event = ev + "rejected" if definite else ("paper_submission_uncertain" if scope is None
                                                     else scope.event_prefix + "_submission_uncertain")
            journal.append(run_id, event, {"client_order_id": client_id, "http_status": exc.status},
                           key=event + ":" + client_id)
            if definite:
                raise
            raise AmbiguousSubmission("Order submission uncertain; reconcile by client_order_id before proceeding") from exc
        journal.append(run_id, ev + "acknowledged", {"client_order_id": client_id, "order": order},
                       key="ack:" + client_id)
        return order

    def cancel(self, order, journal, run_id, *, guard=None):
        """Reconcile before retrying a cancel, at most three attempts per order.

        Cancel acceptance is not confirmation or flatness. A pending cancel is
        observed, not repeated. An unresolved third attempt needs operator review.
        A supplied guard must return exactly True. It checks process/lease
        authority, not entry permission: a halt may still need cancellation.
        """
        self._enabled()
        def check_guard():
            if guard is not None and guard() is not True:
                raise PaperDisabled("Cancellation service is stopping or no longer owns execution")
        check_guard()
        order_id = str(order.get("id", ""))
        client_id = str(order.get("client_order_id", ""))
        if not client_id.startswith("mlab_") or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", order_id):
            raise PaperDisabled("Only this worker's known paper orders may be canceled")
        if not journal.event_by_key("paper-request:" + client_id):
            raise PaperDisabled("Cannot cancel an order absent from the durable request journal")
        fresh = self.order_by_client_id(client_id)
        check_guard()
        if fresh is None or str(fresh.get("id")) != order_id:
            raise BrokerError("Order identity could not be reconciled before cancellation")
        status = fresh.get("status")
        if status in {"filled", "canceled", "expired", "rejected", "replaced"}:
            journal.append(run_id, "paper_cancel_resolved", {"order": fresh},
                           key=f"cancel-resolved:{run_id}:{order_id}:{status}")
            return fresh
        if status == "pending_cancel":
            return fresh
        previous = [e for e in journal.events(event_type="paper_cancel_requested")
                    if e["payload"]["order_id"] == order_id]
        if len(previous) >= 3:
            raise BrokerError("Cancellation retry limit reached; operator reconciliation required")
        if previous and (self.clock()-parse_time(previous[-1]["timestamp"])).total_seconds() < 2:
            return fresh
        attempt = len(previous)+1
        key = f"cancel-request:{order_id}:{attempt}"
        journal.append(run_id, "paper_cancel_requested",
                       {"order_id": order_id, "client_order_id": client_id, "attempt": attempt},
                       key=key, timestamp=self.clock().isoformat())
        try:
            check_guard()
        except Exception:
            journal.append(run_id, "paper_cancel_not_sent",
                           {"order_id": order_id, "client_order_id": client_id, "attempt": attempt,
                            "reason": "execution_gate_changed"},
                           key=f"cancel-not-sent:{order_id}:{attempt}")
            raise
        try:
            self._request("DELETE", "/v2/orders/" + order_id)
            journal.append(run_id, "paper_cancel_accepted", {"order_id": order_id, "confirmed_canceled": False},
                           key=f"cancel-accepted:{order_id}:{attempt}")
            return {**fresh, "cancel_request_accepted": True, "confirmed_canceled": False}
        except BrokerError as exc:
            journal.append(run_id, "paper_cancel_unconfirmed", {"order_id": order_id, "http_status": exc.status},
                           key=f"cancel-unconfirmed:{order_id}:{attempt}")
            raise

    def replace(self, order, journal, run_id, *, limit_price=None, qty=None, guard=None):
        """Replace a journaled paper order. The attempt is durable before the PATCH.

        A missing fill quantity or average price on the result stays unknown.
        It is not stored as zero. Live origins are refused before any request.
        """
        self._enabled()
        assert_paper_broker_url(PAPER_API_HOST)
        blockers = self.config.paper_blockers()
        if blockers:
            raise PaperDisabled("Paper execution is blocked: " + ", ".join(blockers))
        def check_guard():
            if guard is not None and guard() is not True:
                raise PaperDisabled("Replacement service is stopping or no longer owns execution")
        check_guard()
        order_id = str(order.get("id", ""))
        client_id = str(order.get("client_order_id", ""))
        if not client_id.startswith("mlab_") or not re.fullmatch(r"[A-Za-z0-9-]{1,80}", order_id):
            raise PaperDisabled("Only this worker's known paper orders may be replaced")
        original = journal.event_by_key("paper-request:" + client_id)
        if original is None:
            raise PaperDisabled("Cannot replace an order absent from the durable request journal")
        changes = {}
        if qty is not None:
            quantity = Decimal(str(qty))
            if not quantity.is_finite() or quantity <= 0 or quantity != quantity.to_integral_value():
                raise ValueError("Replacement qty must be a positive whole-share amount")
            changes["qty"] = str(int(quantity))
        if limit_price is not None:
            price = Decimal(str(limit_price))
            if not price.is_finite() or price <= 0:
                raise ValueError("Replacement limit price must be positive and finite")
            increment = Decimal("0.01") if price >= 1 else Decimal("0.0001")
            if price != price.quantize(increment):
                raise ValueError("Limit price violates Alpaca equity tick precision")
            changes["limit_price"] = decimal_string(price)
        if not changes:
            raise ValueError("A paper replace needs a new quantity or limit price")
        changes["time_in_force"] = "day"
        fresh = self.order_by_client_id(client_id)
        check_guard()
        if fresh is None or str(fresh.get("id")) != order_id:
            raise BrokerError("Order identity could not be reconciled before replacement")
        if fresh.get("status") in {"filled", "canceled", "expired", "rejected", "replaced"}:
            journal.append(run_id, "paper_replace_resolved",
                           {"order": fresh, "fill": fill_report(fresh)},
                           key=f"replace-resolved:{run_id}:{order_id}:{fresh.get('status')}")
            return fresh
        if (not self.config.large_cap_entries_enabled and original.get("event_type") == "paper_order_requested"
                and fresh.get("side") != "sell"):
            raise PaperDisabled("Large-cap entry replacements are disabled")
        side = fresh.get("side")
        if side not in {"buy", "sell"}:
            raise PaperDisabled("Invalid equity order side before replacement")
        if side == "buy":
            self._require_equity_buy_authority(journal)
            try:
                old_qty = Decimal(str(fresh["qty"]))
                old_price = Decimal(str(fresh["limit_price"]))
                new_qty = Decimal(changes.get("qty", old_qty))
                new_price = Decimal(changes.get("limit_price", old_price))
                if (not old_qty.is_finite() or not old_price.is_finite()
                        or not 0 < new_qty <= old_qty or not 0 < new_price <= old_price):
                    raise ValueError("risk-increasing replacement")
            except (ArithmeticError, ValueError, TypeError, KeyError):
                raise PaperDisabled("A paper equity buy replacement may only reduce existing risk") from None
            original_intent = original["payload"].get("intent") or {}
            self._require_equity_buy_budget(new_qty, new_price, original_intent.get("stop_price"),
                                            RiskConfig(**self.config.risk_overrides),
                                            day_trade=original["event_type"] == "day_trade_order_requested")
        previous = [e for e in journal.events(event_type="paper_replace_requested")
                    if e["payload"]["order_id"] == order_id]
        if len(previous) >= 3:
            raise BrokerError("Replacement retry limit reached; operator reconciliation required")
        attempt = len(previous) + 1
        key = f"replace-request:{order_id}:{attempt}"
        journal.append(run_id, "paper_replace_requested",
                       {"order_id": order_id, "client_order_id": client_id, "attempt": attempt,
                        "request": changes, "fill": fill_report(fresh)},
                       key=key, timestamp=self.clock().isoformat())
        try:
            check_guard()
            if side == "buy":
                self._require_equity_buy_authority(journal)
        except Exception:
            journal.append(run_id, "paper_replace_not_sent",
                           {"order_id": order_id, "client_order_id": client_id, "attempt": attempt,
                            "reason": "execution_gate_changed"},
                           key=f"replace-not-sent:{order_id}:{attempt}")
            raise
        try:
            replaced = self._request("PATCH", "/v2/orders/" + order_id, payload=changes)
        except BrokerError as exc:
            journal.append(run_id, "paper_replace_unconfirmed",
                           {"order_id": order_id, "http_status": exc.status, "fill": fill_report(None)},
                           key=f"replace-unconfirmed:{order_id}:{attempt}")
            raise
        report = fill_report(replaced if isinstance(replaced, dict) else None)
        journal.append(run_id, "paper_replace_acknowledged",
                       {"order_id": order_id, "client_order_id": client_id, "attempt": attempt,
                        "order": replaced, "fill": report},
                       key=f"replace-ack:{order_id}:{attempt}")
        return replaced

