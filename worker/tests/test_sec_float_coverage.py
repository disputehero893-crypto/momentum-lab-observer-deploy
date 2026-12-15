"""SEC float parser and provider refusals from inert EDGAR-shaped evidence.

No network: every provider gets an in-memory transport and a pinned clock.
Synthetic contact User-Agent only.
"""
from datetime import date
import json
from urllib.parse import urlsplit
import unittest

from momentum import sec_float
from momentum.sec_float import SEC_SCAN_REQUEST_BUDGET, SecOutstandingFloatProvider, valid_sec_user_agent
from test_sec_float import ACC, FACT, NOW, UA, InMemorySec, facts, submissions

SESSION = date(2026, 12, 7)


def provider_for(clock=None, **options):
    fetch = InMemorySec(**options)
    provider = SecOutstandingFloatProvider(UA, transport=fetch, clock=clock or (lambda: 0.0))
    return provider, fetch


class SecFloatHelperTests(unittest.TestCase):
    def test_day_requires_strict_iso_dates(self):
        self.assertEqual(sec_float._day("2026-11-20"), date(2026, 11, 20))
        for bad in ("2026/11/20", "2026-1-20", "20261120", " 2026-11-20", None, 20261120, date(2026, 11, 20)):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "invalid EDGAR date"):
                    sec_float._day(bad)

    def test_shares_rows_must_be_a_list_of_objects(self):
        self.assertEqual(sec_float._shares({}, "dei", "EntityCommonStockSharesOutstanding"), [])
        for rows in ("x", {"val": 1}, [1], [{"val": 1}, None]):
            with self.subTest(rows=rows):
                document = {"facts": {"dei": {"Tag": {"units": {"shares": rows}}}}}
                with self.assertRaisesRegex(ValueError, "invalid EDGAR facts"):
                    sec_float._shares(document, "dei", "Tag")

    def test_filing_window_with_uneven_or_missing_columns_is_unverified(self):
        for recent in ({},
                       {"accessionNumber": [ACC], "filingDate": ["2026-11-20"]},
                       {"accessionNumber": [ACC], "filingDate": ["2026-11-20", "2026-11-21"], "form": ["10-Q"]},
                       {"accessionNumber": ACC, "filingDate": "2026-11-20", "form": "10-Q"}):
            with self.subTest(recent=recent):
                self.assertEqual(sec_float._filing_blocker(recent, accession=ACC, filed=date(2026, 11, 20),
                                 measured=date(2026, 11, 19), session_day=SESSION),
                                 "sec_filing_window_unverified")

    def test_periodic_filing_after_cover_supersedes_the_count(self):
        recent = {"accessionNumber": [ACC, "0000000010-26-000002"], "filingDate": ["2026-11-20", "2026-12-01"],
                  "form": ["10-Q", "10-K"]}
        self.assertEqual(sec_float._filing_blocker(recent, accession=ACC, filed=date(2026, 11, 20),
                         measured=date(2026, 11, 19), session_day=SESSION), "sec_share_count_superseded")

    def test_user_agent_needs_a_contact_address(self):
        self.assertTrue(valid_sec_user_agent(UA))
        for bad in ("contact@example.com", "Paper Observatory", "Paper Observatory contact@example",
                    "x" * 300 + " a@b.co", None, b"Paper contact@example.com", "Paper Obs\u00e9 a@b.co"):
            with self.subTest(bad=bad):
                self.assertFalse(valid_sec_user_agent(bad))
                with self.assertRaisesRegex(ValueError, "SEC requires a contact User-Agent"):
                    SecOutstandingFloatProvider(bad, transport=InMemorySec())


class SecFloatProviderRefusalTests(unittest.TestCase):
    def skip_reason(self, **options):
        provider, fetch = provider_for(**options)
        self.assertIsNone(provider.float_shares("ABCD", NOW))
        return provider.status()["last_skip"]

    def test_non_periodic_fact_rows_are_ignored(self):
        document = facts()
        rows = document["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
        rows.append({**FACT, "val": 1, "form": "8-K", "filed": "2026-12-01", "end": "2026-11-30",
                     "accn": "not-an-accession"})
        rows.append({**FACT, "val": 2, "form": "S-1"})
        provider, _ = provider_for(document=document)
        self.assertEqual(provider.float_shares("ABCD", NOW), 8_000_000)
        self.assertIsNone(provider.status()["last_skip"])

    def test_malformed_facts_are_invalid_evidence(self):
        document = facts()
        document["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"] = "8000000"
        self.assertEqual(self.skip_reason(document=document), "sec_invalid_evidence")

    def test_bad_accession_on_a_current_row_is_invalid_evidence(self):
        for accn in ("0000000010-26-00001", "000000001026000001", None, 10):
            with self.subTest(accn=accn):
                self.assertEqual(self.skip_reason(document=facts(accn=accn)), "sec_invalid_evidence")

    def test_two_counts_for_the_same_latest_filing_conflict(self):
        document = facts()
        rows = document["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
        rows.append({**FACT, "val": 9_000_000})
        self.assertEqual(self.skip_reason(document=document), "sec_conflicting_share_count")
        document = facts()
        rows = document["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
        rows.append({**FACT, "accn": "0000000010-26-000009"})
        self.assertEqual(self.skip_reason(document=document), "sec_conflicting_share_count")

    def test_same_count_repeated_for_the_same_filing_is_not_a_conflict(self):
        document = facts()
        rows = document["facts"]["dei"]["EntityCommonStockSharesOutstanding"]["units"]["shares"]
        rows.append(dict(FACT))
        provider, _ = provider_for(document=document)
        self.assertEqual(provider.float_shares("ABCD", NOW), 8_000_000)

    def test_later_periodic_filing_supersedes(self):
        self.assertEqual(self.skip_reason(submission=submissions(filing=("0000000010-26-000002", "2026-12-01", "10-Q"))),
                         "sec_share_count_superseded")

    def test_uneven_submission_columns_are_unverified(self):
        submission = submissions()
        submission["filings"]["recent"]["form"].append("8-K")
        self.assertEqual(self.skip_reason(submission=submission), "sec_filing_window_unverified")

    def test_ticker_directory_that_is_not_an_object_leaves_ticker_unresolved(self):
        provider, fetch = provider_for()
        fetch.docs[("www.sec.gov", "/files/company_tickers.json")] = [{"ticker": "ABCD", "cik_str": 10}]
        self.assertIsNone(provider.float_shares("ABCD", NOW))
        self.assertEqual(provider.last_skip, "sec_ticker_unresolved")
        self.assertEqual(len(fetch.calls), 1)

    def test_malformed_ticker_directory_rows_are_invalid_evidence(self):
        for directory in ({"0": ["ABCD", 10]}, {"0": None},
                          {"0": {"ticker": 5, "cik_str": 10}},
                          {"0": {"ticker": "ABCD", "cik_str": "10"}},
                          {"0": {"ticker": "ABCD", "cik_str": True}},
                          {"0": {"ticker": "ABCD", "cik_str": 0}},
                          {"0": {"ticker": "ABCD", "cik_str": 10**10}}):
            with self.subTest(directory=directory):
                provider, fetch = provider_for(directory=directory)
                self.assertIsNone(provider.float_shares("ABCD", NOW))
                self.assertEqual(provider.last_skip, "sec_invalid_evidence")
                self.assertEqual(len(fetch.calls), 1)


class SecFloatBudgetTests(unittest.TestCase):
    def test_request_budget_runs_out_mid_lookup_without_another_request(self):
        names = ("ABCD", "EFGH", "IJKL")
        fetch = InMemorySec(directory={str(i): {"ticker": name, "cik_str": 10 * (i + 1)}
                                       for i, name in enumerate(names)})
        for i, name in enumerate(names):
            cik = 10 * (i + 1)
            fetch.docs[("data.sec.gov", f"/submissions/CIK{cik:010d}.json")] = {**submissions([name]), "cik": str(cik)}
            fetch.docs[("data.sec.gov", f"/api/xbrl/companyfacts/CIK{cik:010d}.json")] = {**facts(), "cik": cik}
        clock = [0.0]
        provider = SecOutstandingFloatProvider(UA, transport=fetch, clock=lambda: clock[0])
        self.assertEqual(provider.float_shares("ABCD", NOW), 8_000_000)    # directory + 2 = 3 requests
        clock[0] += 60
        self.assertEqual(provider.float_shares("EFGH", NOW), 8_000_000)    # 2 more (directory cached)
        clock[0] += 60
        self.assertIsNone(provider.float_shares("IJKL", NOW))              # submissions uses the last one
        self.assertEqual(provider.last_skip, "sec_scan_budget_exhausted")
        self.assertEqual(len(fetch.calls), SEC_SCAN_REQUEST_BUDGET)
        self.assertNotIn(("data.sec.gov", "/api/xbrl/companyfacts/CIK0000000030.json"),
                         {(host, path) for host, path, _ in fetch.calls})
        # Nothing is cached for the exhausted symbol, and cached symbols still answer without requests.
        self.assertEqual(provider.float_shares("ABCD", NOW), 8_000_000)
        self.assertEqual(len(fetch.calls), SEC_SCAN_REQUEST_BUDGET)
        self.assertIsNone(provider.float_shares("IJKL", NOW))
        self.assertEqual(provider.last_skip, "sec_scan_budget_exhausted")
        # A new scan restores the budget.
        provider.begin_scan(["IJKL"], NOW)
        self.assertEqual(provider.float_shares("IJKL", NOW), 8_000_000)

    def test_exhausted_budget_before_directory_leaves_budget_reason(self):
        provider, fetch = provider_for()
        provider._budget = 0
        self.assertIsNone(provider.float_shares("ABCD", NOW))
        self.assertEqual(provider.last_skip, "sec_scan_budget_exhausted")
        self.assertEqual(fetch.calls, [])


if __name__ == "__main__":
    unittest.main()
