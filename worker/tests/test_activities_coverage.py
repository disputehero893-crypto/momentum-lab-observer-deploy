"""Account-activity import edge cases. PAPER ONLY, fully offline.

No sockets: the paper client gets an in-memory transport that serves invented
activity pages and order identities. Synthetic FAKE credentials. The importer
is read-only; every transport test asserts GET only (no POST/DELETE/PATCH).
"""
from copy import deepcopy
from datetime import datetime
import unittest

from momentum.activities import ActivityImportError, fetch_activities, normalize_activity
from momentum.alpaca import BrokerError, PaperClient
from momentum.config import Config
from test_worker_activities import ACCOUNT, END, START, fill

MUTATING = {"POST", "DELETE", "PATCH", "PUT"}
ORDER_ID = "00000000-0000-4000-8000-0000000000aa"


class Venue:
    """In-memory paper transport: activity pages plus /v2/orders/<id> reads."""

    def __init__(self, pages, orders=None, order_error=None):
        self.pages = list(pages)
        self.orders = dict(orders or {})
        self.order_error = order_error
        self.calls = []
        self.now = datetime.fromisoformat(END.replace("Z", "+00:00"))
        self.client = PaperClient(Config(mode="paper", paper_enabled=True, api_key="FAKE_KEY",
                                         api_secret="FAKE_SECRET"),
                                  transport=self.request, clock=lambda: self.now)

    def request(self, method, url, headers, payload):
        self.calls.append((method, url))
        if "/v2/orders/" in url:
            if self.order_error is not None:
                raise self.order_error
            return deepcopy(self.orders[url.rsplit("/", 1)[-1]])
        return deepcopy(self.pages.pop(0))

    def methods(self):
        return {method for method, _ in self.calls}


def slashless(number=1, **changes):
    row = fill(number, symbol="DOGEUSD", order_id=ORDER_ID)
    row.update(changes)
    return row


class NormalizeEdgeTests(unittest.TestCase):
    def test_crypto_tagged_fee_is_segregated_from_the_equity_ledger(self):
        row = {"id": "20261017000000000::00000001-0000-4000-8000-000000000002", "activity_type": "FEE",
               "date": "2026-10-17", "net_amount": "-0.01", "asset_class": "crypto", "symbol": "BTC/USD"}
        observation = normalize_activity(row)
        self.assertEqual(observation.kind, "segregated_non_equity")
        self.assertIsNone(observation.record)
        self.assertEqual(observation.segregation["pair"], "BTC/USD")
        self.assertEqual(observation.segregation["activity_type"], "FEE")

    def test_symbolless_cfee_with_unparseable_amount_stays_a_blocker(self):
        row = {"id": "20261017000000000::00000002-0000-4000-8000-000000000002", "activity_type": "CFEE",
               "date": "2026-10-17", "net_amount": "not-a-number"}
        observation = normalize_activity(row)
        self.assertEqual(observation.kind, "unsupported")
        self.assertEqual(observation.blockers, ("unattributed_non_equity_fee",))

    def test_crypto_fill_on_unreviewed_symbol_blocks(self):
        observation = normalize_activity(fill(asset_class="crypto", symbol="ZZZ"))
        self.assertEqual(observation.kind, "unsupported")
        self.assertEqual(observation.blockers, ("unreviewed_non_equity_asset",))


class SlashlessOrderIdentityTests(unittest.TestCase):
    def fetch(self, venue, **kw):
        return fetch_activities(venue.client, account_id=ACCOUNT, after=START, until=END, **kw)

    def test_equity_order_identity_turns_slashless_fill_into_an_equity_fill(self):
        order = {"id": ORDER_ID, "asset_class": "us_equity", "symbol": "DOGEUSD", "side": "buy"}
        venue = Venue([[slashless(1), slashless(2, transaction_time="2026-10-16T14:30:01Z")], []],
                      orders={ORDER_ID: order})
        result = self.fetch(venue)
        self.assertEqual([row.kind for row in result.observations], ["fill", "fill"])
        self.assertEqual(result.coverage["blockers"], [])
        order_reads = [url for _, url in venue.calls if "/v2/orders/" in url]
        self.assertEqual(len(order_reads), 1)  # second row reuses the cached identity
        self.assertEqual(venue.methods(), {"GET"})
        self.assertFalse(venue.methods() & MUTATING)

    def test_crypto_order_identity_segregates_the_slashless_fill(self):
        order = {"id": ORDER_ID, "asset_class": "crypto", "symbol": "DOGE/USD", "side": "buy"}
        venue = Venue([[slashless()], []], orders={ORDER_ID: order})
        result = self.fetch(venue)
        self.assertEqual(result.observations[0].kind, "segregated_non_equity")
        self.assertEqual(result.coverage["segregated_non_equity_by_pair"], {"DOGE/USD": 1})
        self.assertFalse(venue.methods() & MUTATING)

    def test_order_lookup_error_or_missing_method_keeps_the_fill_ambiguous(self):
        venue = Venue([[slashless()], []], order_error=BrokerError("broker_unavailable"))
        result = self.fetch(venue)
        self.assertEqual(result.coverage["blockers"], ["ambiguous_slashless_fill_requires_order_identity"])
        self.assertFalse(venue.methods() & MUTATING)

        class NoIdentity:
            def __init__(self, inner):
                self.inner = inner

            def clock(self):
                return self.inner.clock()

            def activity_page(self, **kw):
                return self.inner.activity_page(**kw)

        venue = Venue([[slashless()], []])
        result = fetch_activities(NoIdentity(venue.client), account_id=ACCOUNT, after=START, until=END)
        self.assertEqual(result.coverage["blockers"], ["ambiguous_slashless_fill_requires_order_identity"])
        self.assertFalse(any("/v2/orders/" in url for _, url in venue.calls))
        self.assertEqual(venue.methods(), {"GET"})

    def test_deadline_is_checked_after_each_order_identity_read(self):
        order = {"id": ORDER_ID, "asset_class": "us_equity", "symbol": "DOGEUSD", "side": "buy"}
        venue = Venue([[slashless()], []], orders={ORDER_ID: order})
        ticks = iter([0, 0, 0, 31])
        with self.assertRaisesRegex(ActivityImportError, "^activities_scan_deadline_exceeded$"):
            self.fetch(venue, monotonic=lambda: next(ticks))
        self.assertFalse(venue.methods() & MUTATING)


if __name__ == "__main__":
    unittest.main()
