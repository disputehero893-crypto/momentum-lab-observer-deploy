"""Single paper USD catalog for quote coverage and reviewed entry selection."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_UP
import json
import re
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from .crypto_costs import RANKED_MAX_SPREAD_BPS, crypto_entry_spread_limit, quote_spread_bps
from .crypto_observation import (
    CryptoDataError, CryptoQuoteReader, _constant, _price, _timestamp, _unique_json, build_crypto_watch,
)

PAPER_ASSETS_URL = "https://paper-api.alpaca.markets/v2/assets?asset_class=crypto&status=active"
_PAIR = re.compile(r"[A-Z0-9]{1,32}/USD\Z")
_FIAT_BASES = frozenset({"USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD"})
RANKER = "alpaca_paper_usd_crypto_rank_v3"
WEIGHTS = tuple(map(Decimal, ("0.40", "0.20", "0.20", "0.20")))
SCAN_DOLLAR_VOLUME = Decimal("50000")
MAX_UNITS = 1_000_000
HISTORY_SECONDS = 60
SCAN_INTERVAL = 60
RANK_TTL_SECONDS = 2 * SCAN_INTERVAL
CATALOG_REFRESH = 3600
CATALOG_LIMIT = 300
TOP_N = 3


def review_settings(*, max_spread_bps=RANKED_MAX_SPREAD_BPS):
    return {"policy": RANKER, "assets": "alpaca_paper_active_tradable_usd",
            "market_data": "alpaca_us_free", "top_n": TOP_N, "batch_size": 50,
            "weights": list(map(str, WEIGHTS)), "scan_seconds": SCAN_INTERVAL,
            "rank_ttl_seconds": RANK_TTL_SECONDS, "catalog_seconds": CATALOG_REFRESH,
            "rank_catalog_limit": CATALOG_LIMIT, "max_spread_bps": format(max_spread_bps.normalize(), "f"),
            "min_previous_daily_quote_volume": str(SCAN_DOLLAR_VOLUME),
            "max_units": MAX_UNITS, "momentum_history_seconds": HISTORY_SECONDS}


def is_usd_crypto_pair(pair):
    return (isinstance(pair, str) and _PAIR.fullmatch(pair) is not None
            and pair.split("/", 1)[0] not in _FIAT_BASES)


def assert_paper_assets_url(url):
    if url != "https://paper-api.alpaca.markets/v2/assets?asset_class=crypto&status=active":
        raise CryptoDataError("crypto_assets_host_refused")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise CryptoDataError("crypto_assets_redirect_refused")


def _positive_optional(value):
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("invalid asset quantity")
    number = Decimal(_price(str(value))).normalize()
    if number.as_tuple().exponent < -9:
        raise ValueError("invalid asset quantity")
    return number


class AssetRules:
    def __init__(self, asset):
        self.min_size = _positive_optional(asset.get("min_order_size"))
        self.qty_step = _positive_optional(asset.get("min_trade_increment"))
        self.price_step = _positive_optional(asset.get("price_increment"))
        if not all((self.min_size, self.qty_step, self.price_step)):
            raise ValueError("missing asset precision metadata")

    def floor_qty(self, qty):
        return (qty / self.qty_step).to_integral_value(rounding=ROUND_DOWN) * self.qty_step

    def marketable_limit(self, ask):
        return (ask / self.price_step).to_integral_value(rounding=ROUND_UP) * self.price_step

    def valid_buy(self, qty, price):
        return qty >= self.min_size and qty % self.qty_step == 0 and price % self.price_step == 0


def _number(value):
    return Decimal(_price(str(value) if type(value) is float else value))


def _age(now, stamp):
    return (_timestamp(now)[1] - _timestamp(stamp)[1]) / 1_000_000_000


def _factors(snapshot, now, max_spread_bps):
    if not isinstance(snapshot, dict):
        raise ValueError("snapshot_missing")
    quote, minute, day = (snapshot.get(key) for key in ("latestQuote", "minuteBar", "prevDailyBar"))
    if not all(isinstance(row, dict) for row in (quote, minute, day)):
        raise ValueError("snapshot_incomplete")
    try:
        bid, ask = _number(quote.get("bp")), _number(quote.get("ap"))
        if bid > ask or not 0 <= _age(now, quote.get("t")) <= 120:
            raise ValueError
        if not 0 <= _age(now, minute.get("t")) <= 300 or not 0 <= _age(now, day.get("t")) <= 172800:
            raise ValueError
        close, high, low = (_number(day.get(key)) for key in ("c", "h", "l"))
        if not low <= close <= high:
            raise ValueError
        # Completed previous day is a dollars-traded proxy rather than a rolling window.
        dollars = _number(day.get("v")) * _number(day.get("vw") or day.get("c"))
        mid = (bid + ask) / 2
        minute_move, day_move = mid / _number(minute.get("o")) - 1, mid / close - 1
        spread = quote_spread_bps(bid, ask)
    except (ValueError, ArithmeticError):
        raise ValueError("snapshot_invalid_or_stale") from None
    if spread > max_spread_bps:
        raise ValueError("spread_too_wide")
    if dollars < SCAN_DOLLAR_VOLUME:
        raise ValueError("volume_too_thin")
    if minute_move <= 0 and day_move <= 0:
        raise ValueError("not_rising")
    return ((2 * minute_move + day_move) / 3, dollars, -spread, (high - low) / close)


def rank_pairs(catalog, snapshots, now, *, max_spread_bps=RANKED_MAX_SPREAD_BPS):
    rejected = Counter()
    eligible = {}
    for pair, rules in sorted(catalog.items()):
        try:
            factors = _factors(snapshots.get(pair), now, max_spread_bps)
            if rules is None:
                raise ValueError("instrument_rules_unavailable")
            eligible[pair] = factors
        except ValueError as exc:
            rejected[str(exc)] += 1
    count = len(eligible)
    if not count:
        return [], dict(rejected)
    ranks = []
    for column in zip(*eligible.values()):
        cumulative = 0
        by_value = {}
        for value, ties in sorted(Counter(column).items()):
            by_value[value] = Decimal(2 * cumulative + ties - 1) / (2 * max(1, count - 1))
            cumulative += ties
        ranks.append(by_value)
    scored = [(pair, sum(weight * rank[value] for weight, rank, value in zip(WEIGHTS, ranks, values)))
              for pair, values in eligible.items()]
    return sorted(scored, key=lambda row: (-row[1], row[0])), dict(rejected)


class PaperCryptoUniverse:
    def __init__(self, config, *, transport=None, clock=None, refresh_seconds=CATALOG_REFRESH):
        self.config = config
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.refresh_seconds = refresh_seconds
        self._transport = transport or self._http
        self._opener = build_opener(_NoRedirect())
        self._assets = {}
        self._refresh_after = None
        self.last_error = None
        self._rank_retry_after = None
        self._ranked_at = None
        self._selection = ()
        self._rank_status = {"ok": False, "reason": "crypto_scan_waiting"}

    @property
    def ranked(self):
        return getattr(self.config, "crypto_ranked", False) is True

    def _active_ranks(self):
        elapsed = (self.clock() - self._ranked_at).total_seconds() if self._ranked_at else -1
        if not 0 <= elapsed < RANK_TTL_SECONDS:
            return ()
        return tuple(pair for pair in self._selection if pair in self._assets)

    def entry_pairs(self):
        """Explicit buy authority, independent of the publisher/quote watchlist."""
        if self.ranked:
            return self._active_ranks()
        assets = self.assets()
        return tuple(assets) if self.last_error is None else ()

    @property
    def rank_status(self):
        active = self._active_ranks()
        return {**self._rank_status, "ranked_at": self._ranked_at.isoformat() if self._ranked_at else None,
                "selected": list(active), "retaining_previous": bool(active and not self._rank_status["ok"])}

    def _http(self, method, url, headers, payload):
        assert_paper_assets_url(url)
        if method != "GET" or payload is not None:
            raise CryptoDataError("crypto_assets_method_refused")
        request = Request(url, headers=headers, method="GET")
        with self._opener.open(request, timeout=12) as response:
            body = response.read(4_000_001)
            if len(body) > 4_000_000:
                raise CryptoDataError("crypto_assets_response_too_large")
            return json.loads(body, parse_float=Decimal, parse_constant=_constant,
                              object_pairs_hook=_unique_json)

    def assets(self):
        now = self.clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise CryptoDataError("crypto_assets_clock_invalid")
        if self._refresh_after is not None and now < self._refresh_after:
            return dict(self._assets)
        if (getattr(self.config, "mode", None) != "paper" or not self.config.api_key
                or not self.config.api_secret):
            raise CryptoDataError("crypto_assets_paper_credentials_required")
        assert_paper_assets_url(PAPER_ASSETS_URL)
        headers = {"APCA-API-KEY-ID": self.config.api_key,
                   "APCA-API-SECRET-KEY": self.config.api_secret,
                   "Accept": "application/json"}
        try:
            rows = self._transport("GET", PAPER_ASSETS_URL, headers, None)
            if not isinstance(rows, list):
                raise CryptoDataError("crypto_assets_invalid")
            assets = {}
            for row in rows:
                if (not isinstance(row, dict) or row.get("class", row.get("asset_class")) != "crypto"
                        or row.get("status") != "active" or row.get("tradable") is not True
                        or not is_usd_crypto_pair(row.get("symbol"))):
                    continue
                pair = row["symbol"]
                if pair in assets:
                    raise CryptoDataError("crypto_assets_duplicate")
                asset = {"symbol": pair}
                for field in ("min_order_size", "min_trade_increment", "price_increment"):
                    try:
                        asset[field] = _positive_optional(row.get(field))
                    except (ValueError, ArithmeticError):
                        # Keep quote coverage and require venue precision for entry.
                        asset[field] = None
                assets[pair] = asset
            self._assets = dict(sorted(assets.items()))
            self._refresh_after = now + timedelta(seconds=self.refresh_seconds)
            self.last_error = None
        except (HTTPError, URLError, OSError, ValueError, TypeError, ArithmeticError, CryptoDataError):
            self.last_error = "crypto_assets_unavailable"
            self._refresh_after = now + timedelta(seconds=min(self.refresh_seconds, 60))
        return dict(self._assets)

    def pairs(self):
        return tuple(self.assets())

    def asset_rules(self, pair):
        return self._rules(self.assets().get(pair))

    @staticmethod
    def _rules(asset):
        try:
            return AssetRules(asset) if asset else None
        except (ValueError, ArithmeticError):
            return None

    def refresh_ranking(self, reader):
        """Refresh on due cycles and retain the last success until its TTL expires."""
        if not self.ranked:
            return
        now = self.clock()
        if self._rank_retry_after is not None and now < self._rank_retry_after:
            return
        status = {"ok": False, "reason": "crypto_scan_unavailable", "scan_at": now.isoformat()}
        try:
            assets = self.assets()
            if self.last_error:
                raise CryptoDataError(self.last_error)
            if not 1 <= len(assets) <= CATALOG_LIMIT:
                raise CryptoDataError("crypto_rank_catalog_empty_or_over_limit")
            snapshots = reader.snapshots(tuple(assets))
            if not snapshots:
                raise CryptoDataError("crypto_scan_snapshots_empty")
            finished = self.clock()
            catalog = {pair: self._rules(asset) for pair, asset in assets.items()}
            ranks, rejected = rank_pairs(catalog, snapshots, finished,
                                         max_spread_bps=crypto_entry_spread_limit(self.config))
        except CryptoDataError as exc:
            status["reason"] = exc.code
            if type(exc.status) is int and 100 <= exc.status <= 599:
                status["http_status"] = exc.status
            self._rank_status = status
            return
        except (ValueError, TypeError, KeyError, AttributeError, OSError, ArithmeticError):
            self._rank_status = status
            return
        finally:
            self._rank_retry_after = self.clock() + timedelta(seconds=SCAN_INTERVAL)
        self._selection = tuple(pair for pair, _ in ranks[:TOP_N])
        self._ranked_at = finished
        self._rank_status = {"ok": True, "scan_at": now.isoformat(), "catalog_count": len(assets),
                             "snapshot_count": len(snapshots), "rejects": rejected}


class DynamicCryptoWatchCollector:
    """Fetch every current pair in bounded requests, including held/delisted pairs."""
    def __init__(self, config, *, reader=None, universe=None, clock=None, sticky=None,
                 batch_size=50, max_age_seconds=60):
        self.config = config
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.universe = universe or PaperCryptoUniverse(config, clock=self.clock)
        self.reader = reader or CryptoQuoteReader(config)
        self.sticky = sticky or (lambda: ())
        if type(batch_size) is not int or not 1 <= batch_size <= 50:
            raise ValueError("batch_size must be an integer from 1 to 50")
        self.batch_size = batch_size
        self.max_age_seconds = max_age_seconds
        self._pairs = ()

    def current_pairs(self):
        return self._pairs

    def collect(self):
        if getattr(self.universe, "ranked", False):
            self.universe.refresh_ranking(self.reader)
        discovered = (self.universe.pairs() if getattr(self.config, "crypto_uses_catalog", False)
                      else self.config.crypto_watchlist)
        held = tuple(p for p in self.sticky() if is_usd_crypto_pair(p))
        self._pairs = tuple(dict.fromkeys((*held, *discovered)))
        rows = []
        for start in range(0, len(self._pairs), self.batch_size):
            batch = self._pairs[start:start + self.batch_size]
            try:
                raw = (self.reader.latest_quotes(batch, catalog_batch=True)
                       if isinstance(self.reader, CryptoQuoteReader) else self.reader.latest_quotes(batch))
            except CryptoDataError:
                raw = None
            received = self.clock()
            stamp = build_crypto_watch(raw, batch, received_at=received, collected_at=received,
                                       max_age_seconds=self.max_age_seconds, allow_unbounded=True)
            rows.extend(stamp["rows"])
        finished = self.clock()
        report = build_crypto_watch(None, (), received_at=finished, collected_at=finished,
                                    max_age_seconds=self.max_age_seconds, allow_unbounded=True)
        return {**report, "requested_pairs": list(self._pairs), "rows": rows}
