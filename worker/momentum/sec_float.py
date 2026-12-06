"""No-key, conservative reported shares outstanding for the paper float gate."""
from collections import Counter
from datetime import date, timedelta
import re
import time

from .day_trade_core import local
from .day_trade_data import _Client, _utc, RateLimiter, SEC_DATA_HOST, SEC_WWW_HOST


SEC_FLOAT_MODE = "sec_outstanding"
SEC_FLOAT_POLICY = "edgar_entity_shares_upper_bound_v2"
SEC_SHARE_MAX_AGE_DAYS = 135
SEC_DIRECTORY_TTL = 6 * 3600
SEC_FACT_TTL = 300
SEC_SCAN_REQUEST_BUDGET = 6
_ACCESSION = re.compile(r"[0-9]{10}-[0-9]{2}-[0-9]{6}\Z")
_CONTACT_AGENT = re.compile(r"[ -~]{3,200} [A-Za-z0-9._+%-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,63}\Z", re.ASCII)
_PERIODIC = frozenset({"10-K", "10-Q", "10-K/A", "10-Q/A"})
_OWNERSHIP_ONLY = frozenset({"3", "3/A", "4", "4/A", "5", "5/A", "144", "144/A",
                             "SC 13D", "SC 13D/A", "SC 13G", "SC 13G/A",
                             "SCHEDULE 13D", "SCHEDULE 13D/A", "SCHEDULE 13G", "SCHEDULE 13G/A"})
_REGISTRATION = re.compile(r"(?:S-[13][A-Z]*|424B[0-9]+)(?:/A)?\Z")
_ITEMS = re.compile(r"[0-9]\.[0-9]{2}(?:\s*,\s*[0-9]\.[0-9]{2})*\Z")
_ROUTINE_8K_ITEMS = frozenset({"2.02", "2.04", "2.05", "2.06", "5.05"})
_DERIVATIVE_SUFFIX = re.compile(
    r"(?:W|WS|U|R|[. /-](?:W|WS(?:[./]?[A-Z])?|WSWI|U|R|RT|RTWI|VR)|r(?:w)?|\+(?:[A-Z]|#)?|\^#?)\Z")


def valid_sec_user_agent(value):
    return isinstance(value, str) and _CONTACT_AGENT.fullmatch(value) is not None


def _day(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        raise ValueError("invalid EDGAR date")
    return date.fromisoformat(value)


def _shares(document, taxonomy, tag):
    rows = document.get("facts", {}).get(taxonomy, {}).get(tag, {}).get("units", {}).get("shares", [])
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ValueError("invalid EDGAR facts")
    return rows


def _positive_shares(row):
    count = row.get("val")
    if type(count) is not int or not 1 <= count <= 10**12 or row.get("start") is not None:
        raise ValueError("invalid SEC shares count")
    return count


def _same_common_ticker(tickers, symbol):
    return (isinstance(tickers, list) and symbol in tickers
            and all(isinstance(ticker, str) for ticker in tickers) and len(set(tickers)) == len(tickers)
            and all(ticker == symbol or (ticker.startswith(symbol)
                    and _DERIVATIVE_SUFFIX.fullmatch(ticker[len(symbol):])) for ticker in tickers))


def _filing_blocker(recent, *, accession, filed, measured, session_day):
    columns = [recent.get(field) for field in ("accessionNumber", "filingDate", "form")]
    if not all(isinstance(column, list) for column in columns) or len(set(map(len, columns))) != 1:
        return "sec_filing_window_unverified"
    items = recent.get("items")
    known = False
    for i, (accn, stamp, form) in enumerate(zip(*columns)):
        reported = _day(stamp)
        if accn == accession and reported == filed and form in _PERIODIC:
            known = True
        elif measured <= reported <= session_day and form not in _OWNERSHIP_ONLY:
            # Filing dates do not have times, so include the measurement day.
            if _REGISTRATION.fullmatch(form):
                return "sec_dilutive_filing_after_cover"
            if form not in {"8-K", "8-K/A"}:
                return "sec_share_count_superseded"
            if (not isinstance(items, list) or len(items) != len(columns[0])
                    or not isinstance(items[i], str) or not _ITEMS.fullmatch(items[i].strip())):
                return "sec_filing_window_unverified"
            codes = {item.strip() for item in items[i].split(",")}
            if "3.02" in codes:
                return "sec_dilutive_filing_after_cover"
            if not (codes - {"9.01"} and codes <= _ROUTINE_8K_ITEMS | {"9.01"}):
                return "sec_share_count_superseded"
    return None if known else "sec_filing_window_unverified"


def _reported_bound(document, submissions, *, cik, symbol, session_day):
    if (str(document.get("cik", "")).zfill(10) != cik
            or str(submissions.get("cik", "")).zfill(10) != cik
            or not _same_common_ticker(submissions.get("tickers"), symbol)):
        return None, "sec_issuer_or_class_unverified"
    rows = _shares(document, "dei", "EntityCommonStockSharesOutstanding")
    candidates = []
    for row in rows:
        if row.get("form") not in _PERIODIC:
            continue
        filed, end = _day(row["filed"]), _day(row["end"])
        # Company facts have a filed date instead of an acceptance timestamp.
        # Same-day data can block a candidate, but it cannot authorize one.
        if not end <= filed < session_day:
            continue
        if (session_day - end).days <= SEC_SHARE_MAX_AGE_DAYS:
            count = _positive_shares(row)
            accn = row.get("accn")
            if not isinstance(accn, str) or not _ACCESSION.fullmatch(accn):
                raise ValueError("invalid SEC accession")
            candidates.append((filed, end, accn, count))
    if not candidates:
        return None, "sec_current_share_count_missing"
    latest = max((item[0], item[1]) for item in candidates)
    selected = {(accn, count) for filed, end, accn, count in candidates if (filed, end) == latest}
    if len(selected) != 1:
        return None, "sec_conflicting_share_count"
    (accession, count), = selected
    filed, measured = latest
    blocker = _filing_blocker(submissions.get("filings", {}).get("recent", {}), accession=accession,
                              filed=filed, measured=measured, session_day=session_day)
    if blocker:
        return None, blocker
    # A nearby balance-sheet total can catch a suspected scaling error. Use
    # the larger reported value so the optional check never lowers the bound.
    for row in _shares(document, "us-gaap", "CommonStockSharesOutstanding"):
        if row.get("accn") == accession and measured - timedelta(days=7) <= _day(row["end"]) <= measured:
            if _day(row["filed"]) < session_day:
                count = max(count, _positive_shares(row))
    return count, None


class SecOutstandingFloatProvider:
    """Return an upper bound from whole-entity periodic filings, or unknown."""

    name = SEC_FLOAT_POLICY
    enforce_in_exploration = True

    def __init__(self, user_agent, *, transport=None, clock=time.monotonic):
        if not valid_sec_user_agent(user_agent):
            raise ValueError("SEC requires a contact User-Agent")
        self._headers = {"Accept": "application/json", "User-Agent": user_agent}
        self._clock = clock
        self._client = _Client(transport, 1.5, RateLimiter(4, 1, clock), clock, cooldown=60)
        self._budget = SEC_SCAN_REQUEST_BUDGET
        self._directory = {}
        self._directory_until = None
        self._facts = {}
        self._scan_start = 0
        self._prefetched = False
        self._scan_outcomes = {}
        self.last_skip = None

    def begin_scan(self, symbols, as_of):
        self._budget = SEC_SCAN_REQUEST_BUDGET
        now = self._clock()
        self._facts = {symbol: row for symbol, row in self._facts.items() if row[2] > now}
        self._prefetched = False
        self._scan_outcomes = {}
        self.last_skip = None
        symbols = tuple(dict.fromkeys(symbols))
        if symbols:
            start = self._scan_start % len(symbols)
            for offset in range(len(symbols)):
                index = (start + offset) % len(symbols)
                self._scan_start = index + 1
                before = self._budget
                self.float_shares(symbols[index], as_of)
                self._scan_outcomes[symbols[index]] = self.last_skip
                if self._budget <= 0 or (self._budget < before and self._client.skipped):
                    break
        self._prefetched = True
        for symbol in symbols:
            if symbol not in self._scan_outcomes:
                self.float_shares(symbol, as_of)
                self._scan_outcomes[symbol] = self.last_skip

    def _get(self, url):
        if self._budget <= 0:
            self.last_skip = "sec_scan_budget_exhausted"
            return None
        self._budget -= 1
        return self._client.get_json(url, self._headers)

    def _ticker_cik(self, symbol):
        if self._directory_until is None or self._clock() >= self._directory_until:
            data = self._get(f"{SEC_WWW_HOST}/files/company_tickers.json")
            if not isinstance(data, dict):
                return None
            directory, ambiguous = {}, set()
            for row in data.values():
                if not isinstance(row, dict):
                    raise ValueError("invalid SEC ticker directory")
                ticker, cik = row.get("ticker"), row.get("cik_str")
                if not isinstance(ticker, str) or type(cik) is not int or not 1 <= cik < 10**10:
                    raise ValueError("invalid SEC ticker directory")
                if ticker in directory and directory[ticker] != cik:
                    ambiguous.add(ticker)
                directory[ticker] = cik
            self._directory = {ticker: f"{cik:010d}" for ticker, cik in directory.items() if ticker not in ambiguous}
            self._directory_until = self._clock() + SEC_DIRECTORY_TTL
        return self._directory.get(symbol)

    def float_shares(self, symbol, as_of):
        self.last_skip = None
        try:
            session_day = local(_utc(as_of)).date()
            hit = self._facts.get(symbol)
            if hit is not None and hit[1] == session_day and self._clock() < hit[2]:
                count, _, _, self.last_skip = hit
                return count
            if self._prefetched:
                self.last_skip = self._scan_outcomes.get(symbol) or "sec_scan_evidence_pending"
                return None
            cik = self._ticker_cik(symbol)
            if cik is None:
                self.last_skip = self.last_skip or "sec_ticker_unresolved"
                return None
            submissions = self._get(f"{SEC_DATA_HOST}/submissions/CIK{cik}.json")
            if not isinstance(submissions, dict):
                self.last_skip = self.last_skip or "sec_submissions_unavailable"
                return None
            document = self._get(f"{SEC_DATA_HOST}/api/xbrl/companyfacts/CIK{cik}.json")
            if not isinstance(document, dict):
                self.last_skip = self.last_skip or "sec_facts_unavailable"
                return None
            count, self.last_skip = _reported_bound(document, submissions, cik=cik,
                                                     symbol=symbol, session_day=session_day)
            self._facts[symbol] = (count, session_day, self._clock() + SEC_FACT_TTL, self.last_skip)
            return count
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
            self.last_skip = "sec_invalid_evidence"
            return None

    def status(self):
        return {"provider": self.name, "last_skip": self.last_skip, "last_error": self._client.last_error,
                "skip_reasons": dict(Counter(reason for reason in self._scan_outcomes.values() if reason))}
