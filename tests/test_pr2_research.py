"""Tests for reduced-scope PR 2: unbiased scoring, CLV, separate registry & 4-way comparison."""

import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from analytics.clv import (
    close_calibration_residual,
    collect_ledger_clv,
    compute_clv,
    find_local_close,
)
from analytics.prospective import (
    FORECASTERS,
    build_matched_entries,
    evaluate_experiment,
    ingest_local_snapshots,
)
from analytics.registry import Registry
from analytics.stats import (
    cluster_bootstrap_ci,
    cluster_design_effect,
    load_unlocked_shadow_forecasts,
    minimum_detectable_effect,
    murphy_decomposition,
    paired_brier_diffs,
    unbiased_score_report,
)
from nba_observe import SCHEMA as OBS_SCHEMA
from paper import Ledger
from research import audit_market
from study import start_study
from test_research import T, book, market, pick


class StatsTests(unittest.TestCase):
    def test_murphy_exact_identity_quantile_and_fixed(self):
        pairs = [((i + 1) / 25.0, float(i % 2 == 0 or i > 15)) for i in range(24)]
        for quantile in (True, False):
            m = murphy_decomposition(pairs, n_bins=5, quantile=quantile)
            self.assertEqual(m["n"], 24)
            self.assertLess(m["identity_error"], 1e-12)

    def test_paired_brier_diffs_and_unbiased_score_report(self):
        rows = []
        for i in range(40):
            rows.append(
                {
                    "event_id": f"e{i}",
                    "cluster_id": f"c{i // 4}",
                    "observed_at": T + i,
                    "probability": 0.75 if i % 2 == 0 else 0.25,
                    "baseline": 0.50,
                    "payout": 1.0 if i % 2 == 0 else 0.0,
                }
            )
        # Duplicate later row for e0 must be ignored; fractional & unresolved counted separately.
        rows.append(dict(rows[0], observed_at=T + 999, probability=0.10))
        rows.append({"event_id": "frac", "observed_at": T, "probability": 0.6, "baseline": 0.5, "payout": 0.5})
        rows.append({"event_id": "unres", "observed_at": T, "probability": 0.6, "baseline": 0.5, "payout": None})
        diffs = paired_brier_diffs([rows[0]])
        self.assertAlmostEqual(diffs[0], (0.75 - 1.0) ** 2 - (0.50 - 1.0) ** 2, places=12)
        rep = unbiased_score_report(rows, draws=400, min_events=30, target_brier_diff=0.02)
        self.assertEqual(rep["n_binary_events"], 40)
        self.assertEqual(rep["fractional_excluded"], 1)
        self.assertEqual(rep["unresolved_excluded"], 1)
        self.assertGreater(rep["brier_skill"], 0.7)
        self.assertGreater(rep["log_loss_skill"], 0.5)
        self.assertLess(rep["paired_brier_ci95"][1], 0.0)
        self.assertLess(rep["murphy_model"]["identity_error"], 1e-12)

    def test_cluster_deff_bootstrap_and_mde_sanity(self):
        # Strongly correlated clusters: all members in a cluster share identical value.
        rows = [{"event_id": f"e{i}", "cluster_id": f"c{i // 5}"} for i in range(50)]
        vals = [1.0 if (i // 5) % 2 == 0 else -1.0 for i in range(50)]
        deff = cluster_design_effect(rows, vals)
        self.assertEqual(deff["n_clusters"], 10)
        self.assertGreater(deff["deff"], 4.0)
        self.assertLess(deff["n_eff"], 12.0)
        ci = cluster_bootstrap_ci(rows, vals, draws=500, seed=7)
        self.assertEqual(ci["n_clusters"], 10)
        self.assertIsNotNone(ci["ci95"])
        # Verify MDE formula against analytical variance-reduction benchmark.
        mde_y = minimum_detectable_effect(
            [0.5, -0.5] * 2, alpha=0.05, power=0.80, two_sided=False, target_effect=0.02
        )
        self.assertAlmostEqual(mde_y["sd"], math.sqrt(1.0 / 3.0), places=9)
        self.assertGreater(mde_y["required_n_for_target"], 3000)

    def test_load_unlocked_shadow_forecasts_hides_locked_study(self):
        with tempfile.TemporaryDirectory() as d, Ledger(Path(d) / "paper.sqlite3") as l:
            l.init_account(100)
            start_study(l, "locked-s", days=30, followup=30, mode="raw", now=T + 100)
            # One forecast before study lock (unlocked), one inside lock window (withheld).
            a1 = audit_market(market(events=[{"id": "pre"}], clobTokenIds=["a1", "b1"]), T)
            a2 = audit_market(market(events=[{"id": "in"}], clobTokenIds=["a2", "b2"]), T + 200)
            l.add_forecasts("locked-s", T, [(pick(), a1)])
            l.add_forecasts("locked-s", T + 200, [(pick(), a2)])
            rows, withheld = load_unlocked_shadow_forecasts(l.db, "locked-s")
            self.assertEqual(withheld, 1)
            self.assertEqual([r["event_id"] for r in rows], ["pre"])


class ClvTests(unittest.TestCase):
    def test_compute_clv_fee_aware_and_logit_symmetry(self):
        r1 = compute_clv(0.55, entry_mid=0.50, entry_effective=0.5125)
        self.assertAlmostEqual(r1["clv_pts_gross"], 5.0, places=9)
        self.assertAlmostEqual(r1["clv_pts_net"], 3.75, places=9)
        self.assertAlmostEqual(r1["fee_drag_pts"], 1.25, places=9)
        self.assertAlmostEqual(r1["clv_ev"], 0.55 / 0.5125 - 1.0, places=9)
        r2 = compute_clv(1.0 - 0.55, entry_mid=1.0 - 0.50, entry_effective=1.0 - 0.5125)
        self.assertAlmostEqual(r1["clv_logit"], -r2["clv_logit"], places=12)

    def test_find_local_close_never_uses_post_cutoff_or_network(self):
        with tempfile.TemporaryDirectory() as d:
            obs_path = Path(d) / "nba-observations-v1.sqlite3"
            with sqlite3.connect(obs_path) as db:
                db.executescript(OBS_SCHEMA)
                # Valid quote 40s before cutoff, plus invalid post-cutoff quote.
                db.execute(
                    "INSERT INTO history VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", "c1", "a1", "TeamA", "rh", T + 1000, T + 960, T + 961, T + 955, "0.52", "0.54", "[]"),
                )
                db.execute(
                    "INSERT INTO history VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", "c1", "a1", "TeamA", "rh", T + 1000, T + 1005, T + 1006, T + 1000, "0.90", "0.92", "[]"),
                )
            feed_path = Path(d) / "nba-feed-v1.sqlite3"
            with sqlite3.connect(feed_path) as db:
                db.execute("CREATE TABLE calls(at REAL PRIMARY KEY, remaining INTEGER, games TEXT)")
                games = [
                    {
                        "id": "g1",
                        "sport_key": "basketball_nba",
                        "home_team": "Toronto Raptors",
                        "away_team": "New Orleans Pelicans",
                        "commence_time": T + 1000,
                        "bookmakers": [
                            {
                                "key": k,
                                "last_update": T + 900,
                                "markets": [
                                    {
                                        "key": "h2h",
                                        "outcomes": [
                                            {"name": "Toronto Raptors", "price": 1.8},
                                            {"name": "New Orleans Pelicans", "price": 2.1},
                                        ],
                                    }
                                ],
                            }
                            for k in ("a", "b", "c")
                        ],
                    }
                ]
                db.execute("INSERT INTO calls VALUES(?,?,?)", (T + 910, 100, json.dumps(games)))
            with patch("urllib.request.urlopen", side_effect=AssertionError("no network allowed")):
                c1 = find_local_close(
                    event_id="e1",
                    condition_id="c1",
                    asset_id="a1",
                    cutoff_at=T + 1000,
                    rules_hash="rh",
                    nba_obs_path=obs_path,
                )
                self.assertEqual(c1["close_quality"], "close_60s")
                self.assertAlmostEqual(c1["close_prob"], 0.53, places=9)
                c_ext = find_local_close(
                    event_id="e2",
                    condition_id="c2",
                    asset_id="a2",
                    cutoff_at=T + 1000,
                    outcomes=["Raptors", "Pelicans"],
                    nba_feed_path=feed_path,
                )
                self.assertEqual(c_ext["close_source"], "external_devig_close")
                self.assertEqual(c_ext["close_quality"], "external_close_120s")
                self.assertEqual(c_ext["external_age_to_start_seconds"], 100.0)

    def test_close_calibration_residual_detects_bias(self):
        rows = [
            {"event_id": f"e{i}", "cluster_id": f"c{i}", "payout": 0.0, "close_prob": 0.60}
            for i in range(25)
        ]
        res = close_calibration_residual(rows, draws=400)
        self.assertAlmostEqual(res["mean_residual"], -0.60, places=9)
        self.assertIsNotNone(res["unbiased_warning"])

    def test_unsorted_polymarket_raw_book_uses_best_bid_ask(self):
        # REST /book returns bids ascending (worst first) and asks descending (worst first).
        from analytics.clv import _micro_or_mid

        raw = {
            "bids": [{"price": "0.01", "size": "250000"}, {"price": "0.44", "size": "25"}],
            "asks": [{"price": "0.99", "size": "180000"}, {"price": "0.45", "size": "75"}],
        }
        prob, src = _micro_or_mid(raw)
        self.assertEqual(src, "polymarket_close_micro")
        # Best bid=0.44 (q=25), best ask=0.45 (q=75) => micro = (0.45*25 + 0.44*75)/100 = 0.4425
        self.assertAlmostEqual(prob, 0.4425, places=9)


class RegistryAndProspectiveTests(unittest.TestCase):
    def test_separate_registry_immutability_and_read_only(self):
        with tempfile.TemporaryDirectory() as d:
            reg_path = Path(d) / "research-registry.sqlite3"
            with Registry(reg_path) as reg:
                out = reg.register_experiment("exp1", "test 4-way", FORECASTERS, min_events=50, now=T)
                self.assertEqual(out["status"], "registered")
                with self.assertRaises(ValueError):
                    reg.register_experiment("exp1", "dup", FORECASTERS, now=T)
                entries = build_matched_entries(
                    event_id="e1",
                    condition_id="c1",
                    asset_id="a1",
                    outcome="Yes",
                    rules_hash="rh1",
                    cutoff_at=T + 900,
                    observed_at=T,
                    mid=0.50,
                    change_1h=0.08,
                    sportsbook_prob=0.54,
                    source_tag="unit",
                )
                self.assertEqual(reg.record_forecasts("exp1", entries), 4)
                self.assertEqual(reg.resolve_event("exp1", "e1", "c1", "a1", 1.0, T + 1200), 4)
                with self.assertRaises(sqlite3.IntegrityError):
                    reg.db.execute("DELETE FROM forecast_entries WHERE event_id='e1'")
                with self.assertRaises(sqlite3.IntegrityError):
                    reg.db.execute("UPDATE forecast_entries SET payout=0.0 WHERE event_id='e1'")
                with self.assertRaises(sqlite3.IntegrityError):
                    reg.db.execute("DELETE FROM experiments WHERE experiment_id='exp1'")
            with Registry(reg_path, read_only=True) as ro:
                self.assertEqual(ro.summary()["forecast_entries"], 4)
                with self.assertRaises(PermissionError):
                    ro.register_experiment("exp2", "blocked", FORECASTERS)

    def test_prospective_ingest_matched_cohorts_zero_api_calls(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            obs_path = root / "nba-observations-v1.sqlite3"
            with sqlite3.connect(obs_path) as db:
                db.executescript(OBS_SCHEMA)
                for i in range(4):
                    ext = 0.60 if i < 2 else None
                    db.execute(
                        "INSERT INTO predictions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            f"e{i}", f"c{i}", f"a{i}", "TeamA", "rh",
                            T + 1000 + i, T + i, 0.50, ext, 0.54, 0.46, "{}",
                            1.0 if i % 2 == 0 else 0.0, T + 2000 + i,
                        ),
                    )
            paper_path = root / "paper.sqlite3"
            with Ledger(paper_path) as l:
                l.init_account(100)
                m = market(events=[{"id": "e0"}], conditionId="c0", clobTokenIds=["a0", "b0"], gameStartTime=T + 1000)
                row, _ = l.record(pick(question="NBA", liquidity=2000), T, m)
                filled = l.fill(row["id"], m, book(T + 5, asset_id="a0", market="c0"), T + 5, 5)
                self.assertEqual(filled["status"], "filled")
                l.db.execute(
                    "INSERT INTO observations(signal_id,horizon,observed_at,mid,bid,raw_book) VALUES(?,?,?,?,?,?)",
                    (row["id"], "pre_event", T + 960, "0.52", "0.51", "{}"),
                )
            reg_path = root / "registry.sqlite3"
            with patch("urllib.request.urlopen", side_effect=AssertionError("zero API calls")):
                with Registry(reg_path) as reg:
                    reg.register_experiment("exp4", "4-way", FORECASTERS, min_events=30, now=T)
                    ing = ingest_local_snapshots(reg, "exp4", root, paper_root=root, now=T + 10)
                    self.assertEqual(ing["paid_api_calls"], 0)
                    self.assertEqual(ing["forecasts_added"], 14)  # 2*4 + 2*3
                    self.assertEqual(ing["clv_added"], 1)
                    ev = evaluate_experiment(reg, "exp4", draws=200, record_trial=True)
                    self.assertEqual(ev["paid_api_calls"], 0)
                    self.assertEqual(ev["cohorts"]["internal_matched"]["matched_enrolled_events"], 4)
                    self.assertEqual(ev["cohorts"]["external_matched"]["matched_enrolled_events"], 2)
                    self.assertEqual(ev["clv"]["n_observations"], 1)
                    self.assertGreater(reg.summary()["trials_recorded"], 0)
                    self.assertIn("CPCV / PBO", ev["deferred_methods"])
                # Verify paper.sqlite3 schema was NOT mutated (ledger_migrations stays 17).
                with Ledger(paper_path, read_only=True) as ro:
                    ver = [r[0] for r in ro.db.execute("SELECT version FROM ledger_migrations")]
                    self.assertEqual(ver, [17])
                # Verify collect_ledger_clv alone also returns expected fee-aware row.
                clv_rows = collect_ledger_clv(paper_path, source_db_label="paper")
                self.assertEqual(len(clv_rows), 1)
                self.assertIsNotNone(clv_rows[0]["clv_pts_net"])
                self.assertIsNotNone(clv_rows[0]["clv_logit"])
