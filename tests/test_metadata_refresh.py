import unittest
from unittest.mock import Mock, patch

from execution.metadata import execution_market
from main import direct_market_by_slug
from paper import Ledger
from test_research import T, book, market, pick


class MetadataRefreshTests(unittest.TestCase):
    def setUp(self):
        self.original = market(
            id="123", updatedAt=T - 150, acceptingOrders=True, enableOrderBook=True
        )
        self.lookup = Mock(return_value=dict(self.original))
        self.alternate = Mock(return_value=dict(self.original, updatedAt=T - 37))
        self.trace = []

    def refresh(self, times=(T, T, T)):
        return execution_market(
            self.original, self.lookup, self.alternate, 60, self.trace, iter(times).__next__
        )

    def test_bounded_fallback_keeps_exchange_time(self):
        selected = self.refresh()
        self.assertEqual(selected["updatedAt"], T - 37)
        self.assertEqual(self.original["updatedAt"], T - 150)
        self.assertEqual([r["source"] for r in self.trace], [T - 150, T - 37])
        self.lookup.assert_called_once_with("one")
        self.alternate.assert_called_once_with("one")

    def test_at_limit_uses_first_response(self):
        self.lookup.return_value = dict(self.original, updatedAt=T - 60)
        self.assertEqual(self.refresh()["updatedAt"], T - 60)
        self.alternate.assert_not_called()

    def test_slow_fallback_is_stale_even_if_recent_when_requested(self):
        self.alternate.return_value = dict(self.original, updatedAt=T - 59)
        with self.assertRaisesRegex(ValueError, "stale"):
            self.refresh((T, T, T + 2))
        self.assertEqual(self.trace[-1]["received"], T + 2)
        self.assertEqual(self.alternate.call_count, 1)

    def test_newer_receipt_does_not_refresh_stale_or_regressing_source(self):
        for stamp in (T - 150, T - 190, T + 1, None):
            with self.subTest(stamp=stamp):
                self.alternate.return_value = dict(self.original, updatedAt=stamp)
                with self.assertRaises(ValueError):
                    self.refresh()
        self.original["updatedAt"] = T - 5
        self.alternate.return_value = dict(self.original, updatedAt=T - 10)
        with self.assertRaisesRegex(ValueError, "older than signal"):
            self.refresh()

    def test_conflicting_first_response_never_shops_for_another(self):
        self.lookup.return_value = dict(self.original, acceptingOrders=False)
        with self.assertRaisesRegex(ValueError, "order acceptance"):
            self.refresh()
        self.alternate.assert_not_called()

    def test_conflicting_fallback_cannot_clear_gate(self):
        for changes in [
            dict(conditionId="other"),
            dict(id="456"),
            dict(slug="other"),
            dict(events=[{"id": "other"}]),
            dict(clobTokenIds=["b", "a"]),
            dict(outcomes=["Team B", "Team A"]),
            dict(description="changed"),
            dict(resolutionSource="new"),
            dict(acceptingOrders=None),
            dict(enableOrderBook=False),
            dict(closed=True),
            dict(secondsDelay=10),
            dict(feesEnabled=True, feeSchedule=dict(rate=".05", exponent=1, takerOnly=True)),
        ]:
            with self.subTest(changes=changes):
                self.alternate.return_value = dict(self.original, updatedAt=T, **changes)
                with self.assertRaises(ValueError):
                    self.refresh()

    def test_ledger_rechecks_age_after_quote_latency(self):
        self.lookup.return_value = dict(self.original, updatedAt=T - 60)
        refreshed = self.refresh()
        with Ledger(":memory:") as ledger:
            ledger.init_account(100)
            row, _ = ledger.record(pick(), T, self.original)
            result = ledger.fill(row["id"], refreshed, book(T + 5), T + 5, 5)
            self.assertEqual(result["status"], "rejected")
            self.assertIn("latest_market_timestamp is stale", result["reason"])
            self.assertEqual(ledger.cash(), 100)

    def test_slug_route_is_bounded_and_encoded(self):
        with patch("main.fetch") as fetch:
            direct_market_by_slug("a/b")
            fetch.assert_called_once_with(
                "https://gamma-api.polymarket.com/markets/slug/a%2Fb", timeout=3
            )
