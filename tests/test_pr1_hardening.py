"""Regression tests for PR 1 (v0.18 hardening off commit 52ad694)."""

from datetime import datetime, timezone
from decimal import Decimal as D
import http.client
import json
import math
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from analytics.compare import compare
from analytics.performance import report
from dashboard import _dip_db, _read_db
from execution.settlements import resolve, resolve_batch
from nba16 import SCHEMA as NBA_SCHEMA, scan as nba_scan
from nba_observe import SCHEMA as HISTORY_SCHEMA
from paper import Ledger
from replay import replay_run
from research import audit_market
from risk_guard import RiskLimits
from stream import evaluate_stream, init_stream_db
from strategy_audit import _logloss
from study import start_study
from test_replay_odds import quote
from test_research import T, book, market, pick


class ReadOnlyAndMigrationTests(unittest.TestCase):
    def test_read_only_ledger_never_writes_or_migrates(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "legacy.sqlite3"
            with sqlite3.connect(path) as db:
                db.executescript(
                    """
                    CREATE TABLE account (id INTEGER PRIMARY KEY, initial_cash TEXT NOT NULL);
                    INSERT INTO account VALUES(1, '100');
                    CREATE TABLE signals (
                        id TEXT PRIMARY KEY, observed_at REAL, decision TEXT, status TEXT,
                        reason TEXT, condition_id TEXT, asset_id TEXT, event_id TEXT,
                        outcome TEXT, probability REAL, baseline REAL, cutoff REAL,
                        model_version TEXT, payload TEXT, legacy INTEGER DEFAULT 0,
                        fill TEXT, fill_at REAL, fee_rate TEXT, payout TEXT,
                        settled_at REAL, settlement TEXT
                    );
                    CREATE TABLE scan_runs (
                        id INTEGER PRIMARY KEY, started_at REAL, completed_at REAL,
                        strategy TEXT, status TEXT, summary TEXT, payload TEXT
                    );
                    CREATE TABLE observations (
                        id INTEGER PRIMARY KEY, signal_id TEXT, horizon TEXT,
                        observed_at REAL, mid TEXT, bid TEXT, exit_value TEXT, raw_book TEXT
                    );
                    CREATE TABLE shadow_forecasts (
                        strategy TEXT, event_id TEXT, condition_id TEXT, asset_id TEXT,
                        outcome TEXT, observed_at REAL, probability REAL, baseline REAL,
                        payload TEXT, checked_at REAL, verified_at REAL, payout TEXT, settlement TEXT,
                        PRIMARY KEY(strategy, event_id)
                    );
                    """
                )
            with Ledger(path, read_only=True) as ro:
                self.assertEqual(ro.cash(), D("100"))
                tables = {
                    r[0]
                    for r in ro.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                self.assertNotIn("ledger_migrations", tables)
                self.assertNotIn("fill_checks", tables)
                with self.assertRaises(sqlite3.OperationalError):
                    ro.db.execute("INSERT INTO account VALUES(2, '50')")
            with self.assertRaises(FileNotFoundError):
                Ledger(Path(d) / "missing.sqlite3", read_only=True)

    def test_locked_study_triggers_preserved_on_reopen(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "paper.sqlite3"
            with Ledger(path) as l:
                l.init_account(100)
                start_study(l, "v0.5-test-study", days=30, followup=30, mode="raw", now=T)
            with Ledger(path, read_only=True) as ro:
                row = ro.db.execute(
                    "SELECT final_report FROM forecast_studies WHERE strategy='v0.5-test-study'"
                ).fetchone()
                self.assertIsNone(row[0])
            with Ledger(path) as rw:
                with self.assertRaises(sqlite3.IntegrityError):
                    rw.db.execute("DELETE FROM forecast_studies WHERE strategy='v0.5-test-study'")


class ExecutionAndRiskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "paper.sqlite3"
        self.l = Ledger(self.path)
        self.addCleanup(self.l.db.close)
        self.l.init_account(100)

    def _insert_settled(self, sid, event_id, settled_at, cost, shares, payout):
        fill = json.dumps(
            {
                "shares": str(shares),
                "total_cost": str(cost),
                "fees": "0.10",
                "average_price": str(D(str(cost)) / D(str(shares))),
            }
        )
        self.l.db.execute(
            """INSERT INTO signals
            (id,observed_at,decision,status,condition_id,asset_id,event_id,outcome,
             probability,baseline,model_version,payload,fill,fill_at,fee_rate,payout,settled_at)
            VALUES(?,?,'TRADE_CANDIDATE','settled','c','a',?,'Yes',0.6,0.5,'m','{}',?,?, '0.01',?,?)""",
            (sid, T, event_id, fill, T + 5, str(payout), settled_at),
        )

    def test_simultaneous_losses_and_breakeven_preserve_streak(self):
        # Two distinct losses at the exact same settled_at plus a break-even fill
        # must produce consecutive_losses == 2 (not collapsed to 1 and not reset by 0 PnL).
        self._insert_settled("s1", "e1", T + 100, "2.00", "4.00", "0")
        self._insert_settled("s2", "e2", T + 100, "2.00", "4.00", "0")
        self._insert_settled("s3", "e3", T + 101, "2.00", "4.00", "0.5")  # 0 PnL
        self.l.limits = RiskLimits(max_consecutive_losses=2, cooldown_seconds=3600)
        row, _ = self.l.record(
            pick(question="NBA Game", liquidity=2000), T + 150, market(events=[{"id": "e4"}])
        )
        filled = self.l.fill(
            row["id"], market(events=[{"id": "e4"}], updatedAt=T + 155), book(T + 155), T + 155, 5
        )
        self.assertEqual(filled["status"], "rejected")
        self.assertIn("cooldown", filled["reason"])
        details = json.loads(
            self.l.db.execute(
                "SELECT details FROM fill_checks WHERE signal_id=?", (row["id"],)
            ).fetchone()[0]
        )
        self.assertEqual(details["state"]["consecutive_losses"], 2)
        self.assertEqual(details["diagnostics"]["drawdown_basis"], "realized_only")
        self.assertIsNone(details["diagnostics"]["marked_drawdown"])
        self.assertTrue(any("max_data_age_seconds=60" in w for w in details["diagnostics"]["warnings"]))

    def test_strict_60s_metadata_limit_not_loosened(self):
        # 61-180s metadata must still HALT under unchanged max_data_age_seconds=60.
        self.l.limits = RiskLimits()  # default 60s
        row, _ = self.l.record(pick(question="NBA", liquidity=2000), T, market(updatedAt=T))
        filled = self.l.fill(
            row["id"],
            market(updatedAt=T - 90),
            book(T + 5),
            T + 5,
            5,
        )
        self.assertEqual(filled["status"], "rejected")
        self.assertIn("stale", filled["reason"])
        decision = self.l.db.execute(
            "SELECT decision FROM fill_checks WHERE signal_id=?", (row["id"],)
        ).fetchone()[0]
        self.assertEqual(decision, "HALT")

    def test_nba16_refreshes_market_metadata_post_sleep(self):
        db = sqlite3.connect(":memory:")
        hist = sqlite3.connect(":memory:")
        db.row_factory = hist.row_factory = sqlite3.Row
        db.executescript(NBA_SCHEMA)
        hist.executescript(HISTORY_SCHEMA)
        self.addCleanup(db.close)
        self.addCleanup(hist.close)
        m = dict(
            slug="raptors-pelicans",
            conditionId="c",
            outcomes=["Raptors", "Pelicans"],
            clobTokenIds=["a", "b"],
            active=True,
            closed=False,
            description="rules v1",
            resolutionSource="league",
            eventId="e",
            updatedAt=T,
            gameStartTime=T + 900,
            outcomePrices=[0.4, 0.6],
            feesEnabled=False,
            orderMinSize=5,
        )
        g = dict(
            id="g",
            sport_key="basketball_nba",
            home_team="Toronto Raptors",
            away_team="New Orleans Pelicans",
            commence_time=T + 900,
            bookmakers=[
                dict(
                    key=k,
                    last_update=T,
                    markets=[
                        dict(
                            key="h2h",
                            outcomes=[
                                dict(name="Toronto Raptors", price=1.8),
                                dict(name="New Orleans Pelicans", price=2.1),
                            ],
                        )
                    ],
                )
                for k in "ABC"
            ],
        )
        b = dict(
            market="c",
            asset_id="a",
            timestamp=T,
            bids=[dict(price=".49", size=50)],
            asks=[dict(price=".51", size=50)],
            min_order_size=5,
        )
        api = Mock()
        api.book.side_effect = [b, dict(b, timestamp=T + 5)]
        # Rules changed during sleep -> must reject fill instead of using stale snapshot.
        changed = dict(m, description="rules v2 CHANGED", updatedAt=T + 5)
        res = nba_scan(
            db,
            hist,
            [m],
            [g],
            api,
            iter([T, T, T, T + 5]).__next__,
            lambda _: None,
            refresh=lambda slug: changed,
        )
        self.assertEqual(res["simulated"], 0)
        self.assertEqual(
            db.execute("SELECT reason FROM trial_log WHERE event='e'").fetchone()[0],
            "market_changed",
        )

    def test_nba16_catches_http_exception(self):
        db = sqlite3.connect(":memory:")
        hist = sqlite3.connect(":memory:")
        db.row_factory = hist.row_factory = sqlite3.Row
        db.executescript(NBA_SCHEMA)
        hist.executescript(HISTORY_SCHEMA)
        self.addCleanup(db.close)
        self.addCleanup(hist.close)
        m = dict(
            slug="raptors-pelicans",
            conditionId="c",
            outcomes=["Raptors", "Pelicans"],
            clobTokenIds=["a", "b"],
            active=True,
            closed=False,
            description="rules",
            resolutionSource="league",
            eventId="e",
            updatedAt=T,
            gameStartTime=T + 900,
            outcomePrices=[0.4, 0.6],
            feesEnabled=False,
            orderMinSize=5,
        )
        g = dict(
            id="g",
            sport_key="basketball_nba",
            home_team="Toronto Raptors",
            away_team="New Orleans Pelicans",
            commence_time=T + 900,
            bookmakers=[
                dict(
                    key=k,
                    last_update=T,
                    markets=[
                        dict(
                            key="h2h",
                            outcomes=[
                                dict(name="Toronto Raptors", price=1.8),
                                dict(name="New Orleans Pelicans", price=2.1),
                            ],
                        )
                    ],
                )
                for k in "ABC"
            ],
        )
        b = dict(
            market="c",
            asset_id="a",
            timestamp=T,
            bids=[dict(price=".49", size=50)],
            asks=[dict(price=".51", size=50)],
            min_order_size=5,
        )
        api = Mock()
        api.book.side_effect = [b, http.client.RemoteDisconnected("closed")]
        res = nba_scan(
            db,
            hist,
            [m],
            [g],
            api,
            iter([T, T, T, T + 5]).__next__,
            lambda _: None,
            refresh=lambda slug: dict(m, updatedAt=T + 5),
        )
        self.assertEqual(res["simulated"], 0)
        self.assertEqual(res["rejected_RemoteDisconnected"], 1)

    def _nba_fixture(self, updated_at=T):
        db = sqlite3.connect(":memory:")
        hist = sqlite3.connect(":memory:")
        db.row_factory = hist.row_factory = sqlite3.Row
        db.executescript(NBA_SCHEMA)
        hist.executescript(HISTORY_SCHEMA)
        self.addCleanup(db.close)
        self.addCleanup(hist.close)
        m = dict(
            slug="raptors-pelicans",
            conditionId="c",
            outcomes=["Raptors", "Pelicans"],
            clobTokenIds=["a", "b"],
            active=True,
            closed=False,
            description="rules v1",
            resolutionSource="league",
            eventId="e",
            updatedAt=updated_at,
            gameStartTime=T + 900,
            outcomePrices=[0.4, 0.6],
            feesEnabled=False,
            orderMinSize=5,
        )
        g = dict(
            id="g",
            sport_key="basketball_nba",
            home_team="Toronto Raptors",
            away_team="New Orleans Pelicans",
            commence_time=T + 900,
            bookmakers=[
                dict(
                    key=k,
                    last_update=T,
                    markets=[
                        dict(
                            key="h2h",
                            outcomes=[
                                dict(name="Toronto Raptors", price=1.8),
                                dict(name="New Orleans Pelicans", price=2.1),
                            ],
                        )
                    ],
                )
                for k in "ABC"
            ],
        )
        b = dict(
            market="c",
            asset_id="a",
            timestamp=T,
            bids=[dict(price=".49", size=50)],
            asks=[dict(price=".51", size=50)],
            min_order_size=5,
        )
        return db, hist, m, g, b

    def test_nba16_refreshes_stale_metadata_before_enrollment(self):
        # 1. Stale pre-enrollment metadata refreshed cleanly -> enrolls and simulates.
        db, hist, m, g, b = self._nba_fixture(updated_at=T - 250)
        api = Mock()
        api.book.side_effect = [b, dict(b, timestamp=T + 5)]
        fresh = dict(m, updatedAt=T)
        res = nba_scan(
            db, hist, [m], [g], api, iter([T, T, T, T, T + 5]).__next__, lambda _: None,
            refresh=lambda slug: fresh,
        )
        self.assertEqual((res["enrolled"], res["simulated"]), (1, 1))

        # 2. Stale metadata whose refreshed copy changed rules -> rejected before enrollment.
        db2, hist2, m2, g2, b2 = self._nba_fixture(updated_at=T - 250)
        api2 = Mock()
        api2.book.side_effect = [b2]
        res2 = nba_scan(
            db2, hist2, [m2], [g2], api2, lambda: T, lambda _: None,
            refresh=lambda slug: dict(m2, updatedAt=T, description="rules v2 CHANGED"),
        )
        self.assertEqual((res2["enrolled"], res2["market_changed"]), (0, 1))

        # 3. Stale metadata whose refreshed copy is STILL >180s old -> preserves 180s gate.
        db3, hist3, m3, g3, b3 = self._nba_fixture(updated_at=T - 250)
        api3 = Mock()
        api3.book.side_effect = [b3]
        res3 = nba_scan(
            db3, hist3, [m3], [g3], api3, lambda: T, lambda _: None,
            refresh=lambda slug: dict(m3, updatedAt=T - 181),
        )
        self.assertEqual((res3["enrolled"], res3["timing_or_metadata"]), (0, 1))

    def test_gamma_refresh_hour_only_utc_and_signal_clock(self):
        start = datetime(2026, 12, 31, tzinfo=timezone.utc).timestamp()
        now = start - 900
        db, hist, m, game, book = self._nba_fixture()
        m.update(gameStartTime="2026-12-31 00:00:00+00:00", updatedAt=now - 508)
        game["commence_time"] = start
        for bm in game["bookmakers"]:
            bm["last_update"] = now
        api = Mock()
        api.book.side_effect = [dict(book, timestamp=now), dict(book, timestamp=now + 11)]
        clock = [now]

        def sleep(seconds):
            clock[0] += seconds

        def refresh(slug):
            if clock[0] == now:
                sleep(6)  # HTTP time must not count as post-decision latency.
            return dict(m, gameStartTime="2026-12-31 00:00:00+00",
                        updatedAt="2026-12-30 23:42:33+00")

        result = nba_scan(db, hist, [m], [game], api, lambda: clock[0], sleep, refresh)
        self.assertEqual(result["simulated"], 1)
        row = db.execute("SELECT start,frozen FROM predictions").fetchone()
        self.assertEqual(tuple(row), (start, now + 6))
        self.assertEqual(db.execute("SELECT latency FROM trial_log").fetchone()[0], 5)

    def test_delayed_refresh_rechecks_bounds_before_freezing(self):
        # Metadata age before HTTP, elapsed HTTP time, seconds to tip, book age, enrollment.
        for age, delay, until, book_age, expected in (
            (179, 3, 900, 0, 0),  # 182 seconds old at receipt
            (177, 3, 900, 0, 1),  # 180 inclusive
            (178, 3, 900, 0, 0),
            (-3, 3, 900, 0, 1),   # updated exactly at receipt
            (-4, 3, 900, 0, 0),
            (10, 3, 303, 0, 0),   # cutoff is exclusive
            (10, 3, 304, 0, 1),
            (10, 3, 900, 27, 1),  # book age 30 inclusive
            (10, 3, 900, 28, 0),
        ):
            with self.subTest(age=age, delay=delay, until=until, book_age=book_age):
                db, hist, m, game, book = self._nba_fixture(T - 508)
                m["gameStartTime"] = game["commence_time"] = T + until
                api = Mock()
                api.book.return_value = dict(book, timestamp=T - book_age)
                now = [T]

                def refresh(slug):
                    now[0] += delay
                    return dict(m, updatedAt=T - age)

                result = nba_scan(db, hist, [m], [game], api, lambda: now[0], lambda _: None, refresh)
                self.assertEqual(result["enrolled"], expected)
                self.assertEqual(db.execute("SELECT count(*) FROM predictions").fetchone()[0], expected)

    def test_read_only_stream_report_and_replay_missing_tables(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "no_stream.sqlite3"
            with Ledger(path) as rw:
                rw.init_account(100)
            with Ledger(path, read_only=True) as ro:
                sr = evaluate_stream(ro)
                rr = replay_run(ro)
                self.assertEqual(sr["status"], "no_stream_runs")
                self.assertEqual(sr["reason"], "stream tables missing")
                self.assertEqual(rr["status"], "no_stream_data")
                self.assertEqual(rr["reason"], "stream tables missing")
                self.assertEqual((rr["source_samples"], rr["cohorts"]), (0, []))
                tables = {
                    r[0]
                    for r in ro.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                self.assertNotIn("stream_runs", tables)
                self.assertNotIn("stream_samples", tables)
            # With empty stream tables present, replay_run still returns explicit no-data.
            with Ledger(path) as rw:
                init_stream_db(rw)
            with Ledger(path, read_only=True) as ro:
                rr2 = replay_run(ro)
                self.assertEqual(rr2["status"], "no_stream_data")
                self.assertEqual(rr2["cohorts"], [])


class SettlementRetryTests(unittest.TestCase):
    def test_unvisited_rows_not_penalized_and_transient_not_exponential(self):
        rows = [
            {"strategy": "m", "event_id": str(i), "asset_id": str(i), "condition_id": "c", "outcome": "Yes"}
            for i in range(16)
        ]
        # Force every malformed call to fail so call budget (max_calls=3) runs out.
        api = Mock()
        api.final_payouts.side_effect = ValueError("bad json")
        good, malformed, transient, unvisited, _ = resolve_batch(api, rows, max_calls=3)
        self.assertEqual(good, [])
        self.assertEqual(transient, [])
        self.assertEqual(malformed, [])
        self.assertEqual(len(unvisited), 16)
        # Backward-compat wrapper still returns 3-tuple.
        g2, b2, _ = resolve(api, rows)
        self.assertEqual((g2, len(b2)), ([], 16))

        # Transient error stops immediately (1 call, no bisection) and labels transient.
        api2 = Mock()
        api2.final_payouts.side_effect = TimeoutError("timeout")
        g, m, tr, un, errs = resolve_batch(api2, rows, max_calls=15)
        self.assertEqual(api2.final_payouts.call_count, 1)
        self.assertEqual((g, m, un, len(tr), errs), ([], [], [], 16, ["TimeoutError"]))

    def test_settle_forecasts_leaves_unvisited_untouched_and_transient_flat_backoff(self):
        with tempfile.TemporaryDirectory() as d, Ledger(Path(d) / "p.sqlite3") as l:
            for i in range(2):
                audit = audit_market(market(events=[{"id": str(i)}], clobTokenIds=[str(i), "b"]), T)
                l.add_forecasts("m", T + i, [(pick(), audit)])
            api = Mock()
            api.final_payouts.side_effect = TimeoutError("503")
            r = l.settle_forecasts(api, T + 100)
            self.assertEqual((r["transient"], r["malformed"], r["unvisited"]), (2, 0, 0))
            retries = l.db.execute("SELECT failures, retry_at FROM forecast_retries").fetchall()
            self.assertEqual([(x[0], x[1]) for x in retries], [(0, T + 160), (0, T + 160)])

    def test_paper_settle_classifies_transient_and_malformed_backoff(self):
        with tempfile.TemporaryDirectory() as d, Ledger(Path(d) / "p.sqlite3") as l:
            l.init_account(100)
            row, _ = l.record(pick(question="NBA", liquidity=2000), T, market())
            filled = l.fill(row["id"], market(), book(), T + 5, 5)
            self.assertEqual(filled["status"], "filled")
            api = Mock()
            api.final_payout.side_effect = TimeoutError("net down")
            r1 = l.settle(api, T + 10)
            self.assertEqual(r1["errors"][0]["kind"], "transient")
            r2 = l.settle(api, T + 20)
            self.assertEqual(r2["deferred"], 1)
            self.assertEqual(api.final_payout.call_count, 1)


class ReportingAndComparisonTests(unittest.TestCase):
    def _seed_signal(self, l, sid, event_id, model, avg_price, total_cost, shares, closing, payout, settled_at):
        fill = json.dumps(
            {
                "shares": str(shares),
                "total_cost": str(total_cost),
                "fees": str(round(total_cost - avg_price * shares, 5)),
                "average_price": str(avg_price),
                "slippage_vs_signal_points": "0.0",
            }
        )
        payload = json.dumps({"pick": {"question": "NBA Game", "liquidity": 5000}})
        l.db.execute(
            """INSERT INTO signals
            (id,observed_at,decision,status,condition_id,asset_id,event_id,outcome,
             probability,baseline,model_version,payload,fill,fill_at,fee_rate,payout,settled_at)
            VALUES(?,?,'TRADE_CANDIDATE','settled','c','a',?,'Yes',0.6,0.5,?,?,?,?,'0.05',?,?)""",
            (sid, T, event_id, model, payload, fill, T + 5, str(payout), settled_at),
        )
        if closing is not None:
            l.db.execute(
                "INSERT INTO observations(signal_id,horizon,observed_at,mid,bid,raw_book) VALUES(?,?,?,?,?,?)",
                (sid, "pre_event", T + 20, str(closing), str(closing - 0.01), "{}"),
            )

    def test_clv_fee_inclusive_global_holm_drawdown_and_fractional(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "paper.sqlite3"
            with Ledger(p) as l:
                l.init_account(100)
                # Entry avg_price=0.50, fee=0.0125/sh => effective_entry=0.5125, closing=0.52.
                # Net CLV = +0.75 pts (NOT gross +2.00 pts).
                self._seed_signal(l, "a1", "e1", "m1", 0.50, 5.125, 10.0, 0.52, 1.0, T + 100)
                self._seed_signal(l, "a2", "e2", "m1", 0.50, 5.125, 10.0, 0.52, 0.5, T + 101)
                # Add a second strategy so global Holm denominator is tested across >1 strategies.
                for i in range(35):
                    self._seed_signal(
                        l, f"b{i}", f"eb{i}", "m2", 0.50, 5.0, 10.0, 0.50, 1.0, T + 200 + i
                    )
                    self._seed_signal(
                        l, f"c{i}", f"ec{i}", "m3", 0.50, 5.0, 10.0, 0.50, 1.0, T + 300 + i
                    )
            paths = {"paper": p, "dip_arb": Path(d) / "dip.sqlite3"}
            full = report(paths, {}, _read_db, draws=100, stale=900)
            self.assertEqual(full["skipped_sources"], ["dip_arb"])
            self.assertEqual(full["holm_denominator"], 2)
            by_name = {r["strategy"]: r for r in full["strategies"]}
            m1 = by_name["paper / m1"]
            self.assertAlmostEqual(m1["closing_points"], 0.75, places=6)
            self.assertAlmostEqual(m1["closing_points_gross"], 2.0, places=6)
            self.assertAlmostEqual(m1["closing_fee_drag_points"], 1.25, places=6)
            self.assertAlmostEqual(
                m1["closing_logit"], math.log(0.52 / 0.48) - math.log(0.5125 / 0.4875), places=6
            )
            self.assertAlmostEqual(m1["closing_ev"], 0.52 / 0.5125 - 1.0, places=6)
            self.assertEqual(m1["fractional_excluded"], 1)
            self.assertEqual(m1["drawdown_basis"], "realized_only_no_mtm_history")
            self.assertIsNone(m1["marked_drawdown"])
            # Filtering to m2 must NOT drop holm_p denominator from 2 to 1.
            filtered = report(paths, {"strategy": "paper / m2"}, _read_db, draws=100, stale=900)
            self.assertEqual(len(filtered["strategies"]), 1)
            self.assertEqual(filtered["strategies"][0]["holm_denominator"], 2)
            self.assertEqual(
                filtered["strategies"][0]["holm_p"], by_name["paper / m2"]["holm_p"]
            )

    def test_strategy_audit_logloss_matches_validation_clipping(self):
        self.assertAlmostEqual(_logloss(0.0, 1.0), -math.log(1e-6), places=9)

    def test_dip_db_does_not_claim_net_loss_is_max_drawdown(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(
            """
            CREATE TABLE dip_arb_runs(id INTEGER PRIMARY KEY, starting_cash REAL, config_json TEXT);
            INSERT INTO dip_arb_runs VALUES(1, 100, '{}');
            CREATE TABLE dip_arb_events(
                id INTEGER PRIMARY KEY, timestamp TEXT, leg_status TEXT,
                exit_or_settlement_pnl REAL, details_json TEXT
            );
            INSERT INTO dip_arb_events VALUES(1, '2026-12-29T00:00:00Z', 'CLOSED', -5.0, '{}');
            """
        )
        res = _dip_db(db, T)
        self.assertIsNone(res["max_drawdown"])
        self.assertEqual(res["net_loss_from_start"], 5.0)
        self.assertIn("not_peak_to_trough", res["drawdown_basis"])
        db.close()

    def test_compare_enforces_curve_fees_min_notional_and_pair_skew(self):
        rows = [
            dict(quote(t, i, asset=a, bid=0.19, ask=0.20), condition_id="c")
            for a in "ab"
            for i, t in enumerate([0, 15, 20, 35])
        ]
        # Explicit 5 shares at $0.20 = $1.00 notional < $5.00 minimum -> must reject.
        res_min = compare(rows, {}, [], shares=5, min_shares=5, min_notional=5)
        self.assertEqual(
            res_min["strategies"]["market"]["outcomes"], {"entry_below_min_notional": 1}
        )
        # Curve fee model (rate=0.05 => fee at p=0.50 is 1.25c/sh vs 0.5c flat @ 100bps).
        rows50 = [
            dict(quote(t, i, asset=a, bid=0.49, ask=0.50), condition_id="c")
            for a in "ab"
            for i, t in enumerate([0, 15, 20, 35])
        ]
        res_curve = compare(rows50, {}, [], fee_model={"kind": "curve", "rate": "0.05"})
        self.assertEqual(res_curve["fee_mode"], "curve")
        # 10 shares buy @0.50 (fee 0.125) + sell @0.49 (fee 0.12495) => worse than 0 fee.
        self.assertLess(res_curve["strategies"]["market"]["pnl"], -0.30)
        # Pair timestamp skew > 2s must reject paired_arb explicitly.
        skewed = [
            dict(quote(t, i, asset="a", bid=0.46, ask=0.47), condition_id="c")
            for i, t in enumerate([0, 15, 20, 35])
        ] + [
            dict(quote(t, i, asset="b", bid=0.46, ask=0.47), condition_id="c", source_at=T + t - 5)
            for i, t in enumerate([0, 15, 20, 35])
        ]
        res_skew = compare(skewed, {"a": "b"}, [])
        self.assertEqual(
            res_skew["strategies"]["paired_arb"]["outcomes"], {"pair_skew_rejected": 1}
        )

    def test_improved_price_can_close_pair_without_standalone_baseline(self):
        def quotes(event, improved):
            rows = []
            for side, price in (("a", .69), ("b", .29)):
                for seq, t in enumerate((0, 15, 25, 45)):
                    ask = .68 if improved and side == "a" and t == 25 else price
                    rows.append(dict(quote(t, seq, asset=event + side, event=event,
                                           bid=round(ask - .01, 2), ask=ask), condition_id=event))
            return rows

        rows = quotes("x", True)
        strategies = compare(rows, {"xa": "xb"}, [])["strategies"]
        self.assertEqual(strategies["market"]["outcomes"], {"entry_below_min_notional": 1})
        pair = strategies["paired_arb"]
        self.assertEqual(pair["closed"], 1)
        self.assertIsNotNone(pair["pnl"])
        self.assertIsNone(pair["matched_market_roi"])
        self.assertIsNone(pair["incremental_pnl_per_event"])
        self.assertEqual(pair["evaluable_events"], 0)

        mixed = compare(rows + quotes("y", False), {"xa": "xb", "ya": "yb"}, [])["strategies"]
        self.assertEqual(mixed["paired_arb"]["closed"], 2)
        self.assertEqual(mixed["paired_arb"]["evaluable_events"], 1)
        self.assertEqual(mixed["paired_arb"]["matched_market_roi"], mixed["market"]["roi"])

    def test_compare_paired_sizing_symmetric_and_entry_exit_skew(self):
        # Asymmetric quotes: 0.70 + 0.25 = 0.95 < 1.00.
        # Minimum notional $5 on the cheaper leg (0.25) requires 20.00 shares regardless
        # of whether the 0.70 leg or the 0.25 leg is listed first.
        def build(first_ask, second_ask, entry_skew=0, exit_skew=0):
            ts = [0, 15, 20, 35]
            rows = []
            for i, t in enumerate(ts):
                rows.append(
                    dict(
                        quote(t, i, asset="a", bid=first_ask - 0.01, ask=first_ask),
                        condition_id="c",
                    )
                )
                src = T + t
                if t == 20:
                    src += entry_skew
                elif t == 35:
                    src += exit_skew
                rows.append(
                    dict(
                        quote(t, i, asset="b", bid=second_ask - 0.01, ask=second_ask),
                        condition_id="c",
                        source_at=src,
                    )
                )
            return rows

        fwd = compare(build(0.70, 0.25), {"a": "b"}, [], fee_bps=0)["strategies"]["paired_arb"]
        rev = compare(build(0.25, 0.70), {"a": "b"}, [], fee_bps=0)["strategies"]["paired_arb"]
        self.assertEqual(fwd["closed"], 1)
        self.assertEqual(rev["closed"], 1)
        # Both orderings must trade 20 shares on each leg (total cost = 20 * 0.95 = $19.00).
        self.assertAlmostEqual(fwd["pnl"], rev["pnl"], places=6)
        self.assertAlmostEqual(fwd["roi"], rev["roi"], places=6)
        # Entry skew > 2s rejected even when signal timestamps match.
        entry_bad = compare(build(0.46, 0.47, entry_skew=3), {"a": "b"}, [], fee_bps=0)[
            "strategies"
        ]["paired_arb"]
        self.assertEqual(entry_bad["outcomes"], {"pair_entry_skew_rejected": 1})
        # Exit skew > 2s rejected and preserves unpriced entry cost.
        exit_bad = compare(build(0.46, 0.47, exit_skew=3), {"a": "b"}, [], fee_bps=0)[
            "strategies"
        ]["paired_arb"]
        self.assertEqual(exit_bad["outcomes"], {"pair_exit_skew_rejected": 1})
        self.assertGreater(exit_bad["unpriced_cost"], 0)
