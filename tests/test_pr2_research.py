"""Tests for reduced-scope PR 2: unbiased scoring, CLV, separate registry & 4-way comparison."""

import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from analytics.clv import (
    _micro_or_mid,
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
    log_loss_value,
    logit,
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

    def test_murphy_tied_constant_forecast_order_invariant(self):
        grouped = [(0.5, 1.0)] * 5 + [(0.5, 0.0)] * 5
        alt = [(0.5, 1.0), (0.5, 0.0)] * 5
        mg = murphy_decomposition(grouped, n_bins=5, quantile=True)
        ma = murphy_decomposition(alt, n_bins=5, quantile=True)
        self.assertEqual(mg["bins"], 1)
        self.assertAlmostEqual(mg["reliability"], 0.0, places=12)
        self.assertAlmostEqual(mg["resolution"], 0.0, places=12)
        self.assertAlmostEqual(mg["reliability"], ma["reliability"], places=12)
        self.assertAlmostEqual(mg["resolution"], ma["resolution"], places=12)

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
        rows.append(dict(rows[0], observed_at=T + 999, probability=0.10))
        rows.append({"event_id": "frac", "observed_at": T, "probability": 0.6, "baseline": 0.5, "payout": 0.5})
        rows.append({"event_id": "unres", "observed_at": T, "probability": 0.6, "baseline": 0.5, "payout": None})
        rows.append({"event_id": "booly", "observed_at": T, "probability": 0.6, "baseline": 0.5, "payout": True})
        diffs = paired_brier_diffs([rows[0]])
        self.assertAlmostEqual(diffs[0], (0.75 - 1.0) ** 2 - (0.50 - 1.0) ** 2, places=12)
        rep = unbiased_score_report(rows, draws=400, min_events=30, target_brier_diff=0.02)
        self.assertEqual(rep["n_binary_events"], 40)
        self.assertEqual(rep["fractional_excluded"], 1)
        self.assertEqual(rep["unresolved_excluded"], 1)
        self.assertEqual(rep["invalid_excluded"], 1)
        self.assertGreater(rep["brier_skill"], 0.7)
        self.assertGreater(rep["log_loss_skill"], 0.5)
        self.assertLess(rep["paired_brier_ci95"][1], 0.0)
        self.assertLess(rep["murphy_model"]["identity_error"], 1e-12)

    def test_single_cluster_and_unbalanced_kish_deff(self):
        # Single cluster (k=1, n=40) must NOT report n_eff=40 or underpowered=False.
        single = [
            {
                "event_id": f"e{i}",
                "cluster_id": "only",
                "observed_at": T + i,
                "probability": 0.52,
                "baseline": 0.50,
                "payout": 1.0 if i % 2 == 0 else 0.0,
            }
            for i in range(40)
        ]
        rep = unbiased_score_report(single, draws=200, min_events=30, target_brier_diff=0.02)
        self.assertIsNone(rep["design_effect"]["n_eff"])
        self.assertIsNone(rep["paired_brier_ci95"])
        self.assertTrue(rep["underpowered"])

        # Unbalanced clusters: 1 cluster of 40 + 10 singletons with strong ICC.
        rows = [{"event_id": f"b{i}", "cluster_id": "big"} for i in range(40)] + [
            {"event_id": f"s{i}", "cluster_id": f"small{i}"} for i in range(10)
        ]
        vals = [1.0] * 40 + [-1.0 if i % 2 else 1.0 for i in range(10)]
        deff = cluster_design_effect(rows, vals)
        self.assertGreater(deff["kish_cluster_size"], 30.0)
        self.assertGreater(deff["deff"], 10.0)

        # Low cluster count warning & NaN/draws validation.
        ci_low = cluster_bootstrap_ci(rows[39:41], [0.1, 0.2], draws=100, seed=7)
        self.assertIn("low cluster count", ci_low["warning"])
        with self.assertRaises(ValueError):
            cluster_bootstrap_ci(rows[:2], [0.1, 0.2], draws=0)
        with self.assertRaises(ValueError):
            logit(float("nan"))
        with self.assertRaises(ValueError):
            log_loss_value(float("nan"), 1.0)
        self.assertIsNone(minimum_detectable_effect([float("nan"), 1.0])["mde"])

    def test_cluster_mde_sanity(self):
        mde_y = minimum_detectable_effect(
            [0.5, -0.5] * 2, alpha=0.05, power=0.80, two_sided=False, target_effect=0.02
        )
        self.assertAlmostEqual(mde_y["sd"], math.sqrt(1.0 / 3.0), places=9)
        self.assertGreater(mde_y["required_n_eff_for_target"], 3000)

    def test_load_unlocked_shadow_forecasts_hides_locked_study(self):
        with tempfile.TemporaryDirectory() as d, Ledger(Path(d) / "paper.sqlite3") as l:
            l.init_account(100)
            start_study(l, "locked-s", days=30, followup=30, mode="raw", now=T + 100)
            a1 = audit_market(market(events=[{"id": "pre"}], clobTokenIds=["a1", "b1"]), T)
            a2 = audit_market(market(events=[{"id": "in"}], clobTokenIds=["a2", "b2"]), T + 200)
            l.add_forecasts("locked-s", T, [(pick(), a1)])
            l.add_forecasts("locked-s", T + 200, [(pick(), a2)])
            rows, withheld = load_unlocked_shadow_forecasts(l.db, "locked-s")
            self.assertEqual(withheld, 1)
            self.assertEqual([r["event_id"] for r in rows], ["pre"])


class ClvTests(unittest.TestCase):
    def test_compute_clv_fee_aware_no_silent_logit_fallback(self):
        r1 = compute_clv(0.55, entry_mid=0.50, entry_effective=0.5125)
        self.assertAlmostEqual(r1["clv_pts_gross"], 5.0, places=9)
        self.assertAlmostEqual(r1["clv_pts_net"], 3.75, places=9)
        self.assertAlmostEqual(r1["fee_drag_pts"], 1.25, places=9)
        self.assertEqual(r1["clv_logit_basis"], "effective")
        self.assertAlmostEqual(r1["clv_ev"], 0.55 / 0.5125 - 1.0, places=9)
        r2 = compute_clv(1.0 - 0.55, entry_mid=1.0 - 0.50, entry_effective=1.0 - 0.5125)
        self.assertAlmostEqual(r1["clv_logit"], -r2["clv_logit"], places=12)
        # Invalid entry_effective must NOT silently fall back to gross entry_mid for logit.
        bad = compute_clv(0.95, entry_mid=0.96, entry_effective=1.01)
        self.assertIsNone(bad["clv_pts_net"])
        self.assertIsNone(bad["clv_logit"])
        self.assertIsNone(bad["clv_logit_basis"])

    def test_external_close_outcome_alignment_and_per_book_staleness(self):
        with tempfile.TemporaryDirectory() as d:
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
                                "last_update": T + 950,
                                "markets": [
                                    {
                                        "key": "h2h",
                                        "outcomes": [
                                            {"name": "Toronto Raptors", "price": 4.0},
                                            {"name": "New Orleans Pelicans", "price": 1.3333},
                                        ],
                                    }
                                ],
                            }
                            for k in ("a", "b", "c")
                        ],
                    }
                ]
                db.execute("INSERT INTO calls VALUES(?,?,?)", (T + 960, 100, json.dumps(games)))
            with patch("urllib.request.urlopen", side_effect=AssertionError("no network allowed")):
                # Side 1 (Pelicans) must be ~0.75, NOT inverted ~0.25!
                c_pel = find_local_close(
                    event_id="e1",
                    condition_id="c1",
                    asset_id="b1",
                    cutoff_at=T + 1000,
                    target_outcome="Pelicans",
                    outcomes=["Raptors", "Pelicans"],
                    question="Raptors vs. Pelicans",
                    nba_feed_path=feed_path,
                )
                self.assertGreater(c_pel["close_prob"], 0.70)
                # Non-moneyline market (1H / O/U) must NOT match full-game h2h odds.
                c_prop = find_local_close(
                    event_id="e1",
                    condition_id="c1",
                    asset_id="b1",
                    cutoff_at=T + 1000,
                    target_outcome="Pelicans",
                    outcomes=["Raptors", "Pelicans"],
                    question="Raptors vs. Pelicans: 1H O/U 116.5",
                    nba_feed_path=feed_path,
                )
                self.assertIsNone(c_prop)
            # Two 3-day-old quotes + one fresh quote must be rejected (<3 fresh books).
            stale_feed = Path(d) / "stale-feed.sqlite3"
            with sqlite3.connect(stale_feed) as db:
                db.execute("CREATE TABLE calls(at REAL PRIMARY KEY, remaining INTEGER, games TEXT)")
                games[0]["bookmakers"][0]["last_update"] = T - 259200
                games[0]["bookmakers"][1]["last_update"] = T - 259200
                db.execute("INSERT INTO calls VALUES(?,?,?)", (T + 960, 100, json.dumps(games)))
            self.assertIsNone(
                find_local_close(
                    event_id="e1",
                    condition_id="c1",
                    asset_id="a1",
                    cutoff_at=T + 1000,
                    target_outcome="Raptors",
                    outcomes=["Raptors", "Pelicans"],
                    question="Raptors vs. Pelicans",
                    nba_feed_path=stale_feed,
                )
            )

    def test_find_local_close_history_requires_rules_hash_and_scans_books(self):
        with tempfile.TemporaryDirectory() as d:
            obs_path = Path(d) / "nba-observations-v1.sqlite3"
            with sqlite3.connect(obs_path) as db:
                db.executescript(OBS_SCHEMA)
                db.execute(
                    "INSERT INTO history VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", "c1", "a1", "TeamA", "rh", T + 1000, T + 960, T + 961, T + 955, "0.52", "0.54", "[]"),
                )
                db.execute(
                    "INSERT INTO history VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", "c1", "a1", "TeamA", "rh", T + 1000, T + 1005, T + 1006, T + 1000, "0.90", "0.92", "[]"),
                )
            # Empty rules_hash must NOT match arbitrary history rows.
            self.assertIsNone(
                find_local_close(
                    event_id="e1", condition_id="c1", asset_id="a1",
                    cutoff_at=T + 1000, rules_hash="", nba_obs_path=obs_path,
                )
            )
            c1 = find_local_close(
                event_id="e1", condition_id="c1", asset_id="a1",
                cutoff_at=T + 1000, rules_hash="rh", nba_obs_path=obs_path,
            )
            self.assertEqual(c1["close_quality"], "close_60s")
            self.assertAlmostEqual(c1["close_prob"], 0.53, places=9)

    def test_close_calibration_residual_dedups_by_event_and_detects_bias(self):
        rows = [
            {"event_id": f"e{i}", "cluster_id": f"c{i}", "payout": 0.0, "close_prob": 0.60, "close_quality": "close_60s"}
            for i in range(25)
        ]
        # Duplicate e0 across another portfolio must NOT inflate n beyond 25.
        rows.append(dict(rows[0], close_quality="proxy_5m", close_prob=0.90))
        res = close_calibration_residual(rows, draws=400)
        self.assertEqual(res["n"], 25)
        self.assertAlmostEqual(res["mean_residual"], -0.60, places=9)
        self.assertIsNotNone(res["unbiased_warning"])

    def test_unsorted_polymarket_raw_book_uses_best_bid_ask(self):
        raw = {
            "bids": [{"price": "0.01", "size": "250000"}, {"price": "0.44", "size": "25"}],
            "asks": [{"price": "0.99", "size": "180000"}, {"price": "0.45", "size": "75"}],
        }
        prob, src = _micro_or_mid(raw)
        self.assertEqual(src, "polymarket_close_micro")
        self.assertAlmostEqual(prob, 0.4425, places=9)


class RegistryAndProspectiveTests(unittest.TestCase):
    def test_separate_registry_atomicity_immutability_and_ledger_refusal(self):
        with tempfile.TemporaryDirectory() as d:
            ledger_path = Path(d) / "paper.sqlite3"
            with Ledger(ledger_path) as l:
                l.init_account(100)
            with self.assertRaisesRegex(ValueError, "refusing to open ledger"):
                Registry(ledger_path)

            reg_path = Path(d) / "research-registry.sqlite3"
            with Registry(reg_path) as reg:
                out = reg.register_experiment("exp1", "test 4-way", FORECASTERS, min_events=50, now=T)
                self.assertEqual(out["status"], "registered")
                with self.assertRaises(ValueError):
                    reg.register_experiment("exp1", "dup", FORECASTERS, now=T)
                entries = build_matched_entries(
                    event_id="e1", condition_id="c1", asset_id="a1", outcome="Yes",
                    rules_hash="rh1", cutoff_at=T + 900, observed_at=T,
                    mid=0.50, change_1h=0.08, sportsbook_prob=0.54, source_tag="unit",
                )
                # Batch atomicity: invalid probability on row 2 must roll back row 1.
                bad_batch = [entries[0], dict(entries[1], event_id="e_bad", probability=1.5)]
                with self.assertRaises(ValueError):
                    reg.record_forecasts("exp1", bad_batch)
                self.assertEqual(reg.summary()["forecast_entries"], 0)
                # Unregistered forecaster rejected.
                with self.assertRaises(ValueError):
                    reg.record_forecasts("exp1", [dict(entries[0], forecaster="rogue")])

                self.assertEqual(reg.record_forecasts("exp1", entries), 4)
                self.assertEqual(reg.resolve_event("exp1", "e1", "c1", "a1", 1.0, T + 1200), 4)
                reg.record_clv(
                    [
                        {
                            "source_db": "paper", "record_key": "s1", "close_source": "polymarket_close_mid",
                            "event_id": "e1", "condition_id": "c1", "asset_id": "a1", "outcome": "Yes",
                            "cluster_id": "sports:2026-12-27", "close_quality": "close_60s",
                            "close_prob": 0.55, "recorded_at": T,
                        }
                    ],
                    experiment_id="exp1",
                )
                reg.record_trial("exp1", "momentum", "internal_matched", "paired_brier_diff", -0.01, [-0.02, 0.0], 1, 1, 0.05)
                # Every immutable column/table must reject UPDATE and DELETE.
                for sql in (
                    "DELETE FROM forecast_entries WHERE event_id='e1'",
                    "UPDATE forecast_entries SET payout=0.0 WHERE event_id='e1'",
                    "UPDATE forecast_entries SET cluster_id='tampered' WHERE event_id='e1'",
                    "DELETE FROM experiments WHERE experiment_id='exp1'",
                    "UPDATE experiments SET min_events=1 WHERE experiment_id='exp1'",
                    "UPDATE clv_observations SET close_prob=0.99 WHERE record_key='s1'",
                    "DELETE FROM clv_observations WHERE record_key='s1'",
                    "UPDATE experiment_trials SET estimate=-0.99",
                    "DELETE FROM experiment_trials",
                ):
                    with self.assertRaises(sqlite3.IntegrityError, msg=sql):
                        reg.db.execute(sql)
            with Registry(reg_path, read_only=True) as ro:
                self.assertEqual(ro.summary()["forecast_entries"], 4)
                with self.assertRaises(PermissionError):
                    ro.register_experiment("exp2", "blocked", FORECASTERS)

    def test_prospective_no_splicing_resolves_on_reingest_and_zero_api_calls(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            obs_path = root / "nba-observations-v1.sqlite3"
            v15_path = root / "sports-shadow-v015.sqlite3"
            with sqlite3.connect(obs_path) as db:
                db.executescript(OBS_SCHEMA)
                # e0 initially UNSETTLED, e1 settled, e2 missing external (will test splicing).
                db.execute(
                    "INSERT INTO predictions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e0", "c0", "a0", "TeamA", "rh", T + 1000, T, 0.50, 0.60, 0.54, 0.46, "{}", None, None),
                )
                db.execute(
                    "INSERT INTO predictions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", "c1", "a1", "TeamA", "rh", T + 1001, T + 1, 0.50, None, 0.54, 0.46, "{}", 1.0, T + 2000),
                )
            with sqlite3.connect(v15_path) as db:
                db.executescript(OBS_SCHEMA)
                # Different frozen timestamp & midpoint for e1 -> must NOT splice into external_matched!
                db.execute(
                    "INSERT INTO predictions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    ("e1", "c1", "a1", "TeamA", "rh", T + 1001, T + 500, 0.65, 0.68, 0.69, 0.61, "{}", None, None),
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
                    ing1 = ingest_local_snapshots(reg, "exp4", root, paper_root=root, now=T + 10)
                    self.assertEqual(ing1["paid_api_calls"], 0)
                    self.assertEqual(ing1["clv_added"], 1)
                    # Settle e0 in source DB, re-ingest -> registry entries must resolve!
                    with sqlite3.connect(obs_path) as db:
                        db.execute("UPDATE predictions SET payout=1.0, verified=? WHERE event='e0'", (T + 2000,))
                    ing2 = ingest_local_snapshots(reg, "exp4", root, paper_root=root, now=T + 2010)
                    self.assertEqual(ing2["entries_resolved"], 4)
                    ev = evaluate_experiment(reg, "exp4", draws=200, record_trial=True)
                    self.assertEqual(ev["cohorts"]["internal_matched"]["matched_enrolled_events"], 2)
                    # e1 must NOT be spliced from v15 into obs's e1 external slot.
                    self.assertEqual(ev["cohorts"]["external_matched"]["matched_enrolled_events"], 1)
                    self.assertEqual(ev["cohorts"]["external_matched"]["spliced_excluded"], 1)
                    self.assertIn("by_source_strategy_quality", ev["clv"])
                    self.assertIn("CPCV / PBO", ev["deferred_methods"])
                clv_rows = collect_ledger_clv(paper_path, source_db_label="paper")
                self.assertEqual(len(clv_rows), 1)
                self.assertEqual(clv_rows[0]["details"]["entry_mid_basis"], "fill_mid")
                self.assertEqual(clv_rows[0]["clv_logit_basis"], "effective")
                # build_matched_entries aligns with forward15/nba_observe 0.02 cutoff.
                deg = build_matched_entries(
                    event_id="x", condition_id="cx", asset_id="ax", outcome="Yes",
                    rules_hash="r", cutoff_at=T + 900, observed_at=T,
                    mid=0.50, change_1h=0.015, sportsbook_prob=None, source_tag="u",
                )
                self.assertEqual([e["forecaster"] for e in deg], ["midpoint"])
