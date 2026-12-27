import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock

from sports_odds import (
    Journal,
    build_consensus,
    devig_two_way,
    evaluate_executable_edge,
    fetch_odds_events,
    match_market_to_event,
    odds_to_decimal,
    odds_to_implied,
    report,
    scan,
    shin_devig,
)
from test_research import T, book, market


def _sports_market(outcomes=("Los Angeles Lakers", "Boston Celtics"),
                   question="Los Angeles Lakers vs Boston Celtics",
                   slug="nba-lal-bos",
                   start_ts=T + 3600,
                   **kw):
    m = market(
        slug=slug,
        question=question,
        outcomes=list(outcomes),
        orderMinSize="5",
        **kw,
    )
    m["gameStartTime"] = start_ts
    return m


def _event(ev_id="ev1", home="Lakers", away="Celtics", commence_ts=T + 3600, quotes=None):
    return {
        "event_id": ev_id,
        "home_team": home,
        "away_team": away,
        "commence_time": commence_ts,
        "quotes": quotes if quotes is not None else [
            {"bookmaker": "pinnacle", "source_at": T - 10, "observed_at": T, "odds_a": 1.60, "odds_b": 2.45, "odds_format": "decimal"},
            {"bookmaker": "draftkings", "source_at": T - 20, "observed_at": T, "odds_a": 1.62, "odds_b": 2.40, "odds_format": "decimal"},
        ],
    }


class SportsOddsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.j = Journal(Path(self.tmp.name) / "sports_odds.db")
        self.api = Mock()

    def tearDown(self):
        self.j.db.close()
        self.tmp.cleanup()

    def test_odds_conversions(self):
        self.assertAlmostEqual(odds_to_decimal(2.50, "decimal"), 2.50, places=6)
        self.assertAlmostEqual(odds_to_decimal(-110, "american"), 1.0 + 100.0 / 110.0, places=6)
        self.assertAlmostEqual(odds_to_decimal("+150", "american"), 2.50, places=6)
        self.assertAlmostEqual(odds_to_decimal("5/2", "fractional"), 3.50, places=6)
        self.assertAlmostEqual(odds_to_implied(-100, "american"), 0.50, places=6)
        with self.assertRaises(ValueError):
            odds_to_decimal(-50, "american")
        with self.assertRaises(ValueError):
            odds_to_decimal("0/2", "fractional")
        with self.assertRaises(ValueError):
            odds_to_decimal(1.0, "decimal")

    def test_devig_and_shin_sum_to_one(self):
        dv = devig_two_way(-110, -110, fmt="american")
        self.assertAlmostEqual(dv["multiplicative"], 0.5, places=5)
        self.assertAlmostEqual(dv["power"], 0.5, places=5)
        self.assertAlmostEqual(dv["shin"], 0.5, places=5)
        self.assertGreater(dv["overround"], 0.04)

        sh = shin_devig(1.50, 2.70)
        self.assertAlmostEqual(sh["prob_a"] + sh["prob_b"], 1.0, places=6)
        self.assertGreaterEqual(sh["z"], 0.0)

    def test_consensus_min_books_stale_and_dispersion(self):
        # Single book rejected
        one = [{"bookmaker": "pinnacle", "source_at": T - 5, "odds_a": 1.90, "odds_b": 1.95}]
        self.assertEqual(build_consensus(one, T, min_books=2)["status"], "INSUFFICIENT_BOOKS")

        # All stale rejected
        stale = [
            {"bookmaker": "pinnacle", "source_at": T - 500, "odds_a": 1.90, "odds_b": 1.95},
            {"bookmaker": "draftkings", "source_at": T - 400, "odds_a": 1.91, "odds_b": 1.94},
        ]
        self.assertEqual(build_consensus(stale, T, min_books=2, max_odds_age=120)["status"], "STALE_ODDS")

        # High dispersion rejected
        wide = [
            {"bookmaker": "book1", "source_at": T - 5, "odds_a": 1.40, "odds_b": 3.00},
            {"bookmaker": "book2", "source_at": T - 5, "odds_a": 2.20, "odds_b": 1.70},
        ]
        self.assertEqual(build_consensus(wide, T, min_books=2, max_dispersion=0.10)["status"], "DISPERSION_REJECTED")

        # Valid 2-book consensus
        ok = [
            {"bookmaker": "pinnacle", "source_at": T - 10, "odds_a": 1.90, "odds_b": 1.95},
            {"bookmaker": "draftkings", "source_at": T - 5, "odds_a": 1.92, "odds_b": 1.93},
        ]
        c = build_consensus(ok, T, min_books=2, max_odds_age=120)
        self.assertEqual(c["status"], "OK")
        self.assertEqual(c["book_count"], 2)
        self.assertAlmostEqual(c["fair_prob_a"] + c["fair_prob_b"], 1.0, places=6)

    def test_team_matching_swapped_and_mismatch_rejection(self):
        m_direct = _sports_market(outcomes=("LA Lakers", "Boston Celtics"))
        ev = _event(home="Los Angeles Lakers", away="Boston Celtics")
        res = match_market_to_event(m_direct, [ev])
        self.assertEqual(res["status"], "MATCHED")
        self.assertFalse(res["swapped"])

        # Swapped outcome order
        m_swap = _sports_market(outcomes=("Boston Celtics", "LA Lakers"))
        res_swap = match_market_to_event(m_swap, [ev])
        self.assertEqual(res_swap["status"], "MATCHED")
        self.assertTrue(res_swap["swapped"])

        # Time mismatch rejected
        m_wrong_time = _sports_market(outcomes=("LA Lakers", "Boston Celtics"), start_ts=T + 86400 * 5)
        self.assertEqual(match_market_to_event(m_wrong_time, [ev])["status"], "TIME_MISMATCH")

        # Prop/spread rejected
        m_spread = _sports_market(question="Lakers vs Celtics spread -4.5")
        self.assertEqual(match_market_to_event(m_spread, [ev])["status"], "NON_MONEYLINE")

        # Generic Yes/No rejected
        m_yn = _sports_market(outcomes=("Yes", "No"), question="Will the Lakers win?")
        self.assertEqual(match_market_to_event(m_yn, [ev])["status"], "NON_MONEYLINE")

    def test_executable_edge_accounts_for_depth_and_fees(self):
        # Explicit absent fee metadata triggers --fee-bps fallback
        m_fallback = _sports_market(feesEnabled=None)
        deep_book = book(
            T, asset_id="a", market=m_fallback["conditionId"],
            asks=[{"price": "0.52", "size": "200"}],
            bids=[{"price": "0.50", "size": "200"}],
        )
        res_edge = evaluate_executable_edge(m_fallback, "a", m_fallback["conditionId"], deep_book, fair_prob=0.60,
                                            now=T, notional=D("25"), fee_bps=D("100"), min_edge=0.02)
        self.assertEqual(res_edge["status"], "EDGE")
        self.assertLess(res_edge["net_edge"], res_edge["gross_edge"])

        # Explicit zero-fee metadata keeps net_edge == gross_edge when no slippage
        m_zero = _sports_market(feesEnabled=False)
        res_zero = evaluate_executable_edge(m_zero, "a", m_zero["conditionId"], deep_book, fair_prob=0.60,
                                            now=T, notional=D("25"), fee_bps=D("100"), min_edge=0.02)
        self.assertEqual(res_zero["status"], "EDGE")
        self.assertAlmostEqual(res_zero["net_edge"], res_zero["gross_edge"], places=6)

        # Thin ask ladder drives up effective entry via slippage and kills edge
        thin_book = book(
            T, asset_id="a", market=m_fallback["conditionId"],
            asks=[{"price": "0.52", "size": "5"}, {"price": "0.65", "size": "200"}],
            bids=[{"price": "0.50", "size": "200"}],
        )
        res_no = evaluate_executable_edge(m_fallback, "a", m_fallback["conditionId"], thin_book, fair_prob=0.60,
                                          now=T, notional=D("25"), fee_bps=D("100"), min_edge=0.02)
        self.assertEqual(res_no["status"], "NO_EDGE")
        self.assertGreater(res_no["slippage"], 0.05)

    def test_no_api_key_graceful_and_scan_persistence(self):
        missing = fetch_odds_events(Mock(), api_key="")
        self.assertEqual(missing["status"], "no_api_key")
        self.assertEqual(missing["events"], [])

        s_nokey = scan(self.j, self.api, [], [], odds_source_status="no_api_key",
                       odds_source="the_odds_api", clock=lambda: T)
        self.assertEqual(s_nokey["odds_source_status"], "no_api_key")

        # Full scan with one matched market (edge on outcome a, no edge on b) and one unmatched
        m1 = _sports_market(outcomes=("LA Lakers", "Boston Celtics"))
        m2 = _sports_market(outcomes=("Miami Heat", "Denver Nuggets"), slug="nba-mia-den", question="Heat vs Nuggets", conditionId="0xcond2")
        ev = _event(home="Los Angeles Lakers", away="Boston Celtics")
        self.api.books.return_value = {
            "a": book(T, asset_id="a", market=m1["conditionId"],
                      asks=[{"price": "0.52", "size": "200"}], bids=[{"price": "0.50", "size": "200"}]),
            "b": book(T, asset_id="b", market=m1["conditionId"],
                      asks=[{"price": "0.49", "size": "200"}], bids=[{"price": "0.47", "size": "200"}]),
        }
        summary = scan(self.j, self.api, [m1, m2], [ev], odds_source="file:test.json", clock=lambda: T)
        self.assertEqual(summary["matched_markets"], 1)
        self.assertEqual(summary["status_counts"].get("EDGE"), 1)
        self.assertEqual(summary["status_counts"].get("NO_EDGE"), 1)
        self.assertEqual(summary["status_counts"].get("UNMATCHED"), 1)

        rep = report(self.j, top=10)
        self.assertEqual(rep["scan_count"], 2)
        self.assertEqual(rep["odds_snapshots"], 2)
        self.assertEqual(len(rep["top_edges"]), 1)
        self.assertEqual(rep["top_edges"][0]["outcome"], "LA Lakers")


if __name__ == "__main__":
    unittest.main()
