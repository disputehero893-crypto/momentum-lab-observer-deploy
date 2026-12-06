"""Paper float screening from inert EDGAR-shaped evidence."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from urllib.parse import urlsplit
import unittest

from momentum.config import Config, ConfigError
from momentum.day_trade_data import build_provider_set
from momentum.risk import RiskConfig
from momentum.sec_float import SEC_SCAN_REQUEST_BUDGET, SEC_SHARE_MAX_AGE_DAYS, SecOutstandingFloatProvider
from momentum.small_cap_candle_patterns_iex_v1 import (
    PROFILE_ID, SmallCapCandlePatternsIexV1,
)
from test_stock_paper_exploration import Scanner, row


NOW = datetime(2026, 12, 7, 15, tzinfo=timezone.utc)
ACC = "0000000010-26-000001"
UA = "Paper Observatory contact@example.com"
FACT = {"val": 8_000_000, "filed": "2026-11-20", "end": "2026-11-19", "accn": ACC, "form": "10-Q"}


def facts(**changes):
    return {"cik": 10, "facts": {"dei": {"EntityCommonStockSharesOutstanding": {"units": {
        "shares": [{**FACT, **changes}], "USD": [{**FACT, "val": 1}]}}}}}


def submissions(tickers=None, filing=None):
    filings = [(ACC, "2026-11-20", "10-Q", "")]
    if filing:
        filings.append((*filing, "") if len(filing) == 3 else filing)
    return {"cik": "0000000010", "tickers": tickers if tickers is not None else ["ABCD"],
            "filings": {"recent": dict(zip(("accessionNumber", "filingDate", "form", "items"),
                                           map(list, zip(*filings))))}}


class InMemorySec:
    def __init__(self, *, document=None, submission=None, directory=None):
        self.calls = []
        self.docs = {
            ("www.sec.gov", "/files/company_tickers.json"): directory or {"0": {"ticker": "ABCD", "cik_str": 10}},
            ("data.sec.gov", "/submissions/CIK0000000010.json"): submission or submissions(),
            ("data.sec.gov", "/api/xbrl/companyfacts/CIK0000000010.json"): document or facts(),
        }

    def __call__(self, url, headers, timeout):
        parsed = urlsplit(url)
        self.calls.append((parsed.hostname, parsed.path, headers))
        return 200, json.dumps(self.docs[(parsed.hostname, parsed.path)]).encode()


class SecFloatTests(unittest.TestCase):
    def test_public_sources_need_only_contact_and_cache_whole_issuer(self):
        fetch = InMemorySec()
        provider = SecOutstandingFloatProvider(UA, transport=fetch)
        self.assertEqual(provider.float_shares("ABCD", NOW), 8_000_000)
        self.assertEqual(provider.float_shares("ABCD", NOW), 8_000_000)
        self.assertEqual(len(fetch.calls), 3)
        self.assertEqual({seen[0] for seen in fetch.calls}, {"www.sec.gov", "data.sec.gov"})
        self.assertTrue(all(seen[2] == {"Accept": "application/json", "User-Agent": UA} for seen in fetch.calls))
        self.assertNotIn(UA, str(provider.status()))

    def test_risky_unverified_or_superseded_filings_cannot_be_a_float_bound(self):
        for options, reason in (
            ({"document": facts(cik=20, val=True)}, "sec_invalid_evidence"),
            ({"document": facts(end="2026-07-24")}, "sec_current_share_count_missing"),
            ({"document": facts(filed="2026-12-07")}, "sec_current_share_count_missing"),
            ({"submission": submissions(["ABCD", "EFGH"])}, "sec_issuer_or_class_unverified"),
            ({"submission": submissions(filing=("0000000010-26-000002", "2026-12-01", "8-K"))},
             "sec_filing_window_unverified"),
            ({"submission": submissions(filing=("0000000010-26-000002", "2026-11-20", "S-3"))},
             "sec_dilutive_filing_after_cover"),
        ):
            with self.subTest(reason=reason):
                provider = SecOutstandingFloatProvider(UA, transport=InMemorySec(**options))
                self.assertIsNone(provider.float_shares("ABCD", NOW))
                self.assertEqual(provider.status()["last_skip"], reason)

    def test_cover_date_survives_winter_and_expires_after_135_days(self):
        cover = datetime(2026, 11, 3, 15, tzinfo=timezone.utc)
        clock = [0]
        fetch = InMemorySec(document=facts(end="2026-11-03"))
        provider = SecOutstandingFloatProvider(UA, transport=fetch, clock=lambda: clock[0])
        self.assertEqual(provider.float_shares("ABCD", cover + timedelta(days=120)), 8_000_000)
        clock[0] += 6 * 3600
        self.assertEqual(provider.float_shares("ABCD", cover + timedelta(days=SEC_SHARE_MAX_AGE_DAYS)), 8_000_000)
        clock[0] += 6 * 3600
        provider.begin_scan(["ABCD"], cover + timedelta(days=SEC_SHARE_MAX_AGE_DAYS + 1))
        self.assertIsNone(provider.float_shares("ABCD", cover + timedelta(days=SEC_SHARE_MAX_AGE_DAYS + 1)))
        self.assertEqual(provider.status()["last_skip"], "sec_current_share_count_missing")

    def test_only_routine_8k_items_preserve_evidence_after_cover_date(self):
        for form, items, expected, reason in (
            ("8-K", "2.02, 9.01", 8_000_000, None),
            ("8-K", "2.02, 3.02, 9.01", None, "sec_dilutive_filing_after_cover"),
            ("8-K/A", "3.02,9.01", None, "sec_dilutive_filing_after_cover"),
            ("8-K", "1.01,9.01", None, "sec_share_count_superseded"),
            ("8-K", "2.02,8.01,9.01", None, "sec_share_count_superseded"),
            ("8-K", "9.01", None, "sec_share_count_superseded"),
            ("8-K", "3.02 trailing", None, "sec_filing_window_unverified"),
            ("S-1/A", "", None, "sec_dilutive_filing_after_cover"),
            ("S-3ASR", "", None, "sec_dilutive_filing_after_cover"),
            ("424B5", "", None, "sec_dilutive_filing_after_cover"),
        ):
            with self.subTest(form=form, items=items):
                submission = submissions(filing=("0000000010-26-000002", "2026-11-19", form, items))
                provider = SecOutstandingFloatProvider(UA, transport=InMemorySec(submission=submission))
                self.assertEqual(provider.float_shares("ABCD", NOW), expected)
                self.assertEqual(provider.status()["last_skip"], reason)

    def test_accepts_same_root_derivatives_and_rejects_extra_common_classes(self):
        for tickers in (["ABCD", "ABCDW", "ABCDWS", "ABCDU", "ABCDR"],
                        ["ABCD.WS.A", "ABCD-RT", "ABCD/U", "ABCD+", "ABCDr", "ABCD"]):
            with self.subTest(tickers=tickers):
                provider = SecOutstandingFloatProvider(UA, transport=InMemorySec(submission=submissions(tickers)))
                self.assertEqual(provider.float_shares("ABCD", NOW), 8_000_000)
        for extra in ("ABCD-A", "ABCD.B", "ABCDA", "ABCDK", "ABCDWORLD", "EFGHW"):
            with self.subTest(extra=extra):
                provider = SecOutstandingFloatProvider(UA, transport=InMemorySec(submission=submissions(["ABCD", extra])))
                self.assertIsNone(provider.float_shares("ABCD", NOW))
                self.assertEqual(provider.status()["last_skip"], "sec_issuer_or_class_unverified")

    def test_scan_counts_distinct_float_coverage_reasons_and_retains_attempt_error(self):
        provider = SecOutstandingFloatProvider(UA, transport=InMemorySec())
        provider.begin_scan(["ABCD", "WXYZ", "QRST", "WXYZ"], NOW)
        self.assertIsNone(provider.float_shares("WXYZ", NOW))
        self.assertEqual(provider.status()["last_skip"], "sec_ticker_unresolved")
        self.assertEqual(provider.status()["skip_reasons"], {"sec_ticker_unresolved": 2})
        provider.begin_scan([], NOW)
        self.assertEqual(provider.status()["skip_reasons"], {})
    def test_two_issuers_under_same_ticker_fail_closed_and_no_guessing_units(self):
        doc = facts()
        doc["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"].pop("shares")
        provider = SecOutstandingFloatProvider(UA, transport=InMemorySec(document=doc))
        self.assertIsNone(provider.float_shares("ABCD", NOW))
        directory = {"0": {"ticker": "ABCD", "cik_str": 10}, "1": {"ticker": "ABCD", "cik_str": 11}}
        provider = SecOutstandingFloatProvider(UA, transport=InMemorySec(directory=directory))
        self.assertIsNone(provider.float_shares("ABCD", NOW))
        self.assertEqual(provider.status()["last_skip"], "sec_ticker_unresolved")

    def test_balance_sheet_crosscheck_keeps_larger_number_and_ownership_forms_do_not_invalidate(self):
        doc = deepcopy(facts())
        doc["facts"]["us-gaap"] = {"CommonStockSharesOutstanding": {"units": {
            "shares": [{**FACT, "val": 21_000_000}]}}}
        metadata = submissions(filing=("0000000010-26-000003", "2026-12-03", "4"))
        provider = SecOutstandingFloatProvider(UA, transport=InMemorySec(document=doc, submission=metadata))
        self.assertEqual(provider.float_shares("ABCD", NOW), 21_000_000)

    def test_review_hash_binds_policy_not_refreshed_facts_or_contact_and_no_fmp_call(self):
        base = {"DAY_TRADE_PROFILE": PROFILE_ID, "DAY_TRADE_DATA_PROVIDERS_ENABLED": "true"}
        sec_env = {**base, "DAY_TRADE_FLOAT_MODE": "sec_outstanding", "SEC_EDGAR_USER_AGENT": UA}
        sec = Config.from_env(sec_env)
        self.assertNotEqual(sec.review_hash(), Config.from_env(base).review_hash())
        self.assertEqual(sec.review_hash(), Config.from_env({**sec_env, "SEC_EDGAR_USER_AGENT":
                         "Paper Operations ops@example.com"}).review_hash())
        self.assertNotIn(UA, repr(sec))
        self.assertNotIn(UA, str(sec.public()))
        with self.assertRaisesRegex(ConfigError, "SEC_EDGAR_USER_AGENT"):
            Config.from_env({**sec_env, "SEC_EDGAR_USER_AGENT": "no contact"})
        with self.assertRaisesRegex(ConfigError, "SEC_EDGAR_USER_AGENT"):
            Config.from_env({**sec_env, "SEC_EDGAR_USER_AGENT": "Org somebody\nelse@example.com"})
        fetch = InMemorySec()
        providers = build_provider_set({**sec_env, "FMP_API_KEY": "unused"}, float_mode=sec.day_trade_float_mode,
                                       sec_user_agent=sec.sec_edgar_user_agent, transport=fetch)
        for exploration in (False, True):
            instance = SmallCapCandlePatternsIexV1(
                RiskConfig(paper_exploration_enabled=exploration),
                replace(providers, gainers_scanner=Scanner([row("ABCD"), row("WXYZ")])))
            instance.start_session(NOW.date())
            decisions = instance.refresh_candidates(NOW)
            self.assertIn("reported_shares_outstanding_upper_bound", decisions["ABCD"].values())
            self.assertIn("float_unknown", decisions["WXYZ"]["reasons"])
            self.assertNotIn("float_unknown", decisions["ABCD"]["reasons"])
        self.assertTrue(all(seen[0].endswith("sec.gov") for seen in fetch.calls))

    def test_rotating_scan_keeps_request_budget_and_reaches_lower_ranked_symbols(self):
        symbols = [f"AAA{n}" for n in range(8)]
        fetch = InMemorySec(directory={str(i): {"ticker": name, "cik_str": i + 10}
                                       for i, name in enumerate(symbols)})
        for i, name in enumerate(symbols, 10):
            fetch.docs[("data.sec.gov", f"/submissions/CIK{i:010d}.json")] = {**submissions([name]), "cik": str(i)}
            fetch.docs[("data.sec.gov", f"/api/xbrl/companyfacts/CIK{i:010d}.json")] = {**facts(), "cik": i}
        clock = [0]
        provider = SecOutstandingFloatProvider(UA, transport=fetch, clock=lambda: clock[0])
        reached = set()
        for _ in range(8):
            before = len(fetch.calls)
            provider.begin_scan(symbols, NOW)
            reached.update(name for name in symbols if provider.float_shares(name, NOW) is not None)
            self.assertLessEqual(len(fetch.calls) - before, SEC_SCAN_REQUEST_BUDGET)
            clock[0] += 60
        self.assertEqual(reached, set(symbols))
