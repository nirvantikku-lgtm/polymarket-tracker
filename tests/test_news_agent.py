import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from news_agent import (ResearchStore, analyze_market, analyze_with_executable_book,
                        fetch_paid_news, fetch_rss_atom, offline_mode,
                        parse_rss_atom, paid_news_enabled, update_resolved_outcomes)
from test_research import T, book

NOW = 1_800_000_000.0


def _market(**overrides):
    data = {
        "market_id": "market-acme-1",
        "question": "Will Acme receive regulatory approval?",
        "resolution_criteria": "Resolve YES if the Agency approves Acme before the stated deadline.",
        "end_date": "2027-02-01T00:00:00Z",
        "yes_ask": "0.45",
        "no_ask": "0.57",
    }
    data.update(overrides)
    return data


def _news(source="Source", domain="source.example", headline="Agency approves Acme application", body="The Agency approved Acme before the deadline.", published_at=None, path="story"):
    return {
        "headline": headline,
        "body": body,
        "source": source,
        "url": f"https://{domain}/{path}",
        "published_at": published_at or "2027-01-15T07:00:00Z",
    }


def _three_positive():
    return [
        _news("News One", "one.example", path="acme-approved"),
        _news("News Two", "two.example", headline="Acme permit confirmed after Agency committee vote", body="The Agency confirmed approval for Acme after a committee vote.", path="report"),
        _news("News Three", "three.example", headline="After six-month review, Agency approved Acme filing", body="The Agency approved Acme following an extended review.", path="update"),
    ]


class NewsAgentTests(unittest.TestCase):
    def test_rss_atom_valid_entries_missing_dates_and_malformed_xml(self):
        stamp = datetime.fromtimestamp(NOW - 60, timezone.utc).isoformat()
        rss = f'''<?xml version="1.0"?><rss version="2.0"><channel><item><title>Agency approves Acme</title><link>https://news.example/acme?utm_source=rss</link><description>Agency approved Acme.</description><pubDate>{datetime.fromtimestamp(NOW - 60, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")}</pubDate></item><item><title>Missing date Acme</title><link>https://news.example/no-date</link></item></channel></rss>'''
        items = parse_rss_atom(rss, "https://news.example/feed", now=NOW)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://news.example/acme")
        self.assertEqual(items[0]["published_at"], stamp)
        self.assertEqual(parse_rss_atom("<rss><broken>", "https://news.example/feed", now=NOW), [])

        atom = f'''<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Acme permit approved</title><link href="https://atom.example/item?fbclid=abc"/><summary>Agency approved Acme.</summary><updated>{stamp}</updated></entry></feed>'''
        atom_items = parse_rss_atom(atom, "https://atom.example/feed", now=NOW)
        self.assertEqual(len(atom_items), 1)
        self.assertEqual(atom_items[0]["url"], "https://atom.example/item")

    def test_rss_fetch_timeout_and_tracking_url_deduplication(self):
        stamp = datetime.fromtimestamp(NOW - 60, timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        xml = f'''<rss><channel><item><title>Agency approves Acme application</title><link>https://wire.example/story?utm_source=a&amp;id=7</link><pubDate>{stamp}</pubDate></item><item><title>Different headline Acme result</title><link>https://www.wire.example/story?id=7&amp;fbclid=track</link><pubDate>{stamp}</pubDate></item></channel></rss>'''.encode()
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = xml
        opener = Mock(return_value=response)
        items = fetch_rss_atom("https://wire.example/feed", timeout=2, now=NOW, opener=opener)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["url"], "https://wire.example/story?id=7")
        self.assertEqual(opener.call_args.kwargs["timeout"], 2)
        self.assertEqual(fetch_rss_atom("https://wire.example/feed", opener=Mock(side_effect=TimeoutError)), [])

    def test_paid_adapter_stays_disabled_without_both_environment_values(self):
        with unittest.mock.patch.dict("os.environ", {}, clear=True):
            self.assertFalse(paid_news_enabled())
            self.assertEqual(fetch_paid_news(), [])

    def test_stale_and_invalid_utc_news_fail_closed(self):
        news = [
            _news("Old", "old.example", published_at="2027-01-01T00:00:00Z"),
            _news("No timezone", "local.example", published_at="2027-01-15T07:00:00"),
            _news("Offset not UTC", "offset.example", published_at="2027-01-15T08:00:00+01:00"),
            _news("Fresh", "fresh.example"),
        ]
        result = analyze_market(_market(), news, now=NOW, max_age_seconds=86400,
                               min_independent_sources=2, fee_bps=0, slippage_bps=0)
        self.assertEqual(result["decision"], "NO_SIGNAL")
        self.assertEqual(result["independent_source_count"], 1)
        self.assertEqual(result["quality_drops"]["stale news"], 1)
        self.assertEqual(result["quality_drops"]["missing or non-UTC published_at"], 2)
        self.assertIn("requires at least 2", result["reason"])

    def test_syndicated_duplicates_do_not_count_as_independent_sources(self):
        first = _news("Wire A", "wire-a.example", headline="Agency approves Acme application", path="story?utm_source=feed")
        copy = _news("Wire B", "wire-b.example", headline="Agency approves Acme application", path="story?utm_campaign=syndication")
        result = analyze_market(_market(), [first, copy], now=NOW,
                               min_independent_sources=2, fee_bps=0, slippage_bps=0)
        self.assertEqual(result["decision"], "NO_SIGNAL")
        self.assertEqual(result["independent_source_count"], 1)
        self.assertEqual(result["quality_drops"].get("duplicate or syndicated article"), 1)

    def test_conflicting_independent_sources_fail_closed(self):
        news = _three_positive()[:2] + [
            _news("News Three", "three.example", headline="After laboratory audit, Agency rejects Acme request", body="The Agency rejected Acme's filing after laboratory review and a formal request for revisions.", path="rejection")
        ]
        result = analyze_market(_market(), news, now=NOW,
                               min_independent_sources=3, min_confidence=0,
                               min_net_edge=-1, fee_bps=0, slippage_bps=0)
        self.assertEqual(result["decision"], "NO_SIGNAL")
        self.assertAlmostEqual(result["conflict_rate"], 1 / 3, places=5)
        self.assertIn("conflicting", result["reason"])
        self.assertEqual({row["direction"] for row in result["evidence"]}, {"YES", "NO"})

    def test_fee_and_slippage_can_close_apparent_edge(self):
        market = _market(yes_ask="0.60", no_ask="0.42")
        no_cost = analyze_market(market, _three_positive(), now=NOW,
                                 min_independent_sources=3, fee_bps=0, slippage_bps=0)
        high_cost = analyze_market(market, _three_positive(), now=NOW,
                                   min_independent_sources=3, fee_bps=700, slippage_bps=700)
        self.assertEqual(no_cost["decision"], "YES")
        self.assertEqual(high_cost["decision"], "NO_SIGNAL")
        self.assertLess(high_cost["net_edge"], 0.03)
        self.assertIn("net edge below threshold", high_cost["reason"])

    def test_missing_api_key_uses_deterministic_offline_mode(self):
        result = analyze_market(_market(), _three_positive(), now=NOW,
                                min_independent_sources=3, fee_bps=0, slippage_bps=0)
        self.assertTrue(offline_mode())
        self.assertEqual(result["scoring_mode"], "deterministic_offline")
        self.assertNotIn("api_key", result)
        self.assertEqual(result["decision"], "YES")

    def test_repeated_input_is_deterministic_and_cites_evidence(self):
        args = (_market(), _three_positive())
        options = {"now": NOW, "min_independent_sources": 3, "fee_bps": 25, "slippage_bps": 10}
        first = analyze_market(*args, **options)
        second = analyze_market(*args, **options)
        self.assertEqual(first, second)
        self.assertEqual(first["decision"], "YES")
        self.assertEqual(first["independent_source_count"], 3)
        self.assertEqual(len(first["cited_urls"]), 3)
        self.assertTrue(all(e["evidence_snippet"] and e["published_at"].endswith("+00:00") for e in first["evidence"]))

    def test_resolution_wording_ambiguity_reduces_confidence(self):
        clear = analyze_market(_market(), _three_positive(), now=NOW,
                               min_independent_sources=3, min_confidence=0,
                               min_net_edge=-1, fee_bps=0, slippage_bps=0)
        ambiguous = analyze_market(_market(resolution_criteria="This may resolve YES if the Agency approves Acme, at its discretion."),
                                   _three_positive(), now=NOW, min_independent_sources=3,
                                   min_confidence=0, min_net_edge=-1, fee_bps=0, slippage_bps=0)
        self.assertLess(ambiguous["confidence"], clear["confidence"])
        self.assertGreater(ambiguous["ambiguous_criteria_cues"], 0)

    def test_store_uses_wal_atomic_rows_and_integrity_check(self):
        result = analyze_market(_market(), _three_positive(), now=NOW,
                                min_independent_sources=3, fee_bps=0, slippage_bps=0)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "news.sqlite3"
            with ResearchStore(path) as store:
                self.assertEqual(store.db.execute("PRAGMA journal_mode").fetchone()[0], "wal")
                row_id = store.record(result)
                row = store.db.execute("SELECT market_id,independent_source_count,estimated_prob,heuristic_prob,book_price,net_edge,model_version,market_resolved_outcome,decision FROM news_research WHERE id=?", (row_id,)).fetchone()
                self.assertEqual(row[0], "market-acme-1")
                self.assertEqual(row[1], 3)
                self.assertEqual(row[2], row[3])
                self.assertEqual(row[6], "news-v1-deterministic")
                self.assertIsNone(row[7])
                self.assertEqual(row[8], "YES")
                self.assertEqual(store.integrity_check(), ["ok"])
                store.record_resolution(row_id, "YES")
                self.assertEqual(store.calibration_rows()[0]["market_resolved_outcome"], "YES")

    def test_executable_book_adapter_passes_prices_and_assumptions(self):
        market = {
            "market_id": "market-acme-1", "slug": "acme-approval", "conditionId": "condition-1",
            "outcomes": '["Yes", "No"]', "clobTokenIds": '["yes-asset", "no-asset"]',
            "question": "Will Acme receive regulatory approval?",
            "resolution_criteria": "The Agency approved Acme before the stated deadline.",
            "end_date": "2027-02-01T00:00:00Z",
        }
        api = Mock()
        api.book.side_effect = [
            book(at=T, asset_id="yes-asset", market="condition-1", asks=[{"price":"0.40","size":"100"}], bids=[{"price":"0.39","size":"100"}]),
            book(at=T, asset_id="no-asset", market="condition-1", asks=[{"price":"0.60","size":"100"}], bids=[{"price":"0.59","size":"100"}]),
        ]
        result = analyze_with_executable_book(market, _three_positive(), api=api, now=T,
                                              minimum_depth_notional=10, fee_bps=100, slippage_bps=50,
                                              min_independent_sources=3)
        self.assertEqual(result["book_status"], "OK")
        self.assertEqual(result["candidate_side"], "YES")
        self.assertEqual(result["cost_assumptions"], {"fee_bps":"100", "slippage_bps":"50"})
        self.assertGreater(float(result["book_depth"]["yes_notional"]), 0)

    def test_stale_and_empty_books_fail_closed(self):
        market = {
            "market_id": "market-acme-1", "slug": "acme-approval", "conditionId": "condition-1",
            "outcomes": '["Yes", "No"]', "clobTokenIds": '["yes-asset", "no-asset"]',
            "question": "Will Acme receive regulatory approval?",
            "resolution_criteria": "The Agency approved Acme before the stated deadline.",
            "end_date": "2027-02-01T00:00:00Z",
        }
        stale_api = Mock()
        stale_api.book.return_value = book(at=T-60, asset_id="yes-asset", market="condition-1")
        stale = analyze_with_executable_book(market, _three_positive(), api=stale_api, now=T,
                                             fee_bps=100, slippage_bps=50)
        self.assertEqual(stale["decision"], "NO_SIGNAL")
        self.assertIn("stale", stale["reason"])

        empty_api = Mock()
        empty_api.book.side_effect = [
            book(at=T, asset_id="yes-asset", market="condition-1", asks=[], bids=[{"price":"0.39","size":"100"}]),
        ]
        empty = analyze_with_executable_book(market, _three_positive(), api=empty_api, now=T,
                                             fee_bps=100, slippage_bps=50)
        self.assertEqual(empty["decision"], "NO_SIGNAL")
        self.assertIn("empty", empty["reason"])

    def test_insufficient_executable_depth_fails_closed(self):
        market = {
            "market_id": "market-acme-1", "slug": "acme-approval", "conditionId": "condition-1",
            "outcomes": '["Yes", "No"]', "clobTokenIds": '["yes-asset", "no-asset"]',
        }
        api = Mock()
        api.book.return_value = book(at=T, asset_id="yes-asset", market="condition-1",
                                     asks=[{"price":"0.40","size":"1"}], bids=[{"price":"0.39","size":"100"}])
        result = analyze_with_executable_book(market, [], api=api, now=T,
                                              minimum_depth_notional=10, fee_bps=100, slippage_bps=50)
        self.assertEqual(result["decision"], "NO_SIGNAL")
        self.assertIn("insufficient executable ask depth", result["reason"])

    def _record_market_result(self, store, market_id):
        result = analyze_market(_market(market_id=market_id), [], now=NOW,
                                fee_bps=0, slippage_bps=0)
        return store.record(result)

    def test_resolution_updater_skips_open_market(self):
        with tempfile.TemporaryDirectory() as directory, ResearchStore(Path(directory) / "news.db") as store:
            self._record_market_result(store, "open-market")
            api = Mock()
            lookup = Mock(return_value={"closed": False})
            result = update_resolved_outcomes(store, api, market_lookup=lookup)
            self.assertEqual(result["checked"], 1)
            self.assertEqual(result["updated"], 0)
            self.assertEqual(result["skipped"], 1)
            api.final_payouts.assert_not_called()
            self.assertIsNone(store.calibration_rows()[0]["market_resolved_outcome"])

    def test_resolution_updater_updates_verified_market_once(self):
        market = {"closed": True, "conditionId": "cond", "outcomes": '["Yes", "No"]',
                  "clobTokenIds": '["yes-asset", "no-asset"]'}
        with tempfile.TemporaryDirectory() as directory, ResearchStore(Path(directory) / "news.db") as store:
            self._record_market_result(store, "resolved-market")
            api = Mock()
            api.final_payouts.return_value = {
                "yes-asset": {"payout": "1"}, "no-asset": {"payout": "0"}}
            lookup = Mock(return_value=market)
            first = update_resolved_outcomes(store, api, market_lookup=lookup)
            second = update_resolved_outcomes(store, api, market_lookup=lookup)
            self.assertEqual(first["updated"], 1)
            self.assertEqual(second["checked"], 0)
            self.assertEqual(store.calibration_rows()[0]["market_resolved_outcome"], "YES")
            api.final_payouts.assert_called_once()

    def test_resolution_updater_does_not_overwrite_existing_resolution(self):
        with tempfile.TemporaryDirectory() as directory, ResearchStore(Path(directory) / "news.db") as store:
            row_id = self._record_market_result(store, "already-resolved")
            store.record_resolution(row_id, "NO")
            api = Mock()
            result = update_resolved_outcomes(store, api, market_lookup=Mock())
            self.assertEqual(result["checked"], 0)
            self.assertEqual(store.calibration_rows()[0]["market_resolved_outcome"], "NO")
            api.final_payouts.assert_not_called()

    def test_missing_fee_slippage_or_market_prices_fail_closed(self):
        result = analyze_market(_market(), _three_positive(), now=NOW,
                                min_independent_sources=3)
        self.assertEqual(result["decision"], "NO_SIGNAL")
        self.assertIn("fee_bps and slippage_bps", result["reason"])
        bad_price = analyze_market(_market(yes_ask="1.0"), _three_positive(), now=NOW,
                                   min_independent_sources=3, fee_bps=0, slippage_bps=0)
        self.assertEqual(bad_price["decision"], "NO_SIGNAL")


if __name__ == "__main__":
    unittest.main()
