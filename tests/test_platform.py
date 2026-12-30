import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock
from analytics.compare import compare
from analytics.validation import walk_forward, paired_sign, holm
from analytics.monitor import publish
from dashboard import performance
from paper import Ledger
from research import audit_market
from risk_guard import RiskLimits
from stream import choose_assets
from test_research import market, book, pick, T
from test_replay_odds import quote


class PaperIntegration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "paper.sqlite3"
        self.l = Ledger(self.path)
        self.addCleanup(self.l.db.close)
        self.l.init_account(100)

    def execute(self, delay=5):
        row, _ = self.l.record(
            pick(question="NBA Finals", liquidity=2000), T, market(secondsDelay=5)
        )
        return self.l.fill(row["id"], market(secondsDelay=delay), book(), T + 5, 5)

    def test_delay_increase(self):
        self.assertIn("latency", self.execute(30)["reason"])
        self.assertEqual(self.l.cash(), 100)

    def test_loss_limit_decision_and_migration(self):
        self.l.limits = RiskLimits(max_open_positions=0)
        self.assertEqual(self.execute()["status"], "rejected")
        with Ledger(self.path) as reopened:
            self.assertEqual(
                reopened.db.execute("SELECT decision FROM fill_checks").fetchone()[0], "REJECT"
            )
            self.assertEqual(reopened.cash(), 100)
            self.assertEqual(
                reopened.db.execute("SELECT count(*) FROM ledger_migrations").fetchone()[0], 1
            )

    def test_switch(self):
        self.l.switch = self.root / "STOP"
        self.l.switch.touch()
        self.assertIn("kill-switch", self.execute()["reason"])
        self.assertEqual(
            self.l.db.execute("SELECT decision FROM fill_checks").fetchone()[0], "HALT"
        )

    def test_settlement_bad_token_rotates(self):
        for i in range(51):
            audit = audit_market(market(events=[{"id": str(i)}], clobTokenIds=[str(i), "b"]), T)
            self.l.add_forecasts("m", T + i, [(pick(), audit)])

        def settle(tokens):
            if any(t[0] == "0" for t in tokens):
                raise ValueError("invalid")
            return {a: {"payout": "1"} for a, c, o in tokens}

        api = Mock()
        api.final_payouts.side_effect = settle
        r = self.l.settle_forecasts(api, T + 100)
        self.assertEqual((r["deferred"], r["resolved"]), (1, 49))
        self.assertEqual(self.l.settle_forecasts(api, T + 101)["resolved"], 1)
        self.assertEqual(self.l.settle_forecasts(api, T + 102)["checked"], 0)
        self.assertEqual(
            self.l.db.execute("SELECT count(*) FROM forecast_retries").fetchone()[0], 1
        )

    def test_monitor_and_filter(self):
        self.assertEqual(self.execute()["status"], "filled")
        api = Mock()
        api.final_payout.return_value = {"payout": "0"}
        self.l.settle(api, T + 10)
        paths = {"paper": self.path}
        r = performance(paths, {"category": "sports", "liquidity": "500"}, 60)["strategies"][0]
        self.assertLess(r["pnl"], 0)
        self.assertEqual(r["drawdown"], -r["pnl"])
        self.assertEqual(r["scores"]["n"], 1)
        self.assertEqual(r["missing_close"], 1)
        self.assertFalse(performance(paths, {"liquidity": "3000"}, 60)["strategies"])
        with self.assertRaises(ValueError):
            performance(paths, {"low": "nan"}, 60)
        publish(self.root, self.root / "reports")
        self.assertTrue(json.loads((self.root / "reports/latest.json").read_text())["strategies"])


class Research(unittest.TestCase):
    def test_folds_hide_late_labels(self):
        rows = [
            dict(
                event_id=str(i),
                observed_at=i,
                settled_at=i + 0.5,
                probability=0.9,
                baseline=0.6,
                payout=1,
            )
            for i in range(80)
        ]
        self.assertEqual(walk_forward(rows)[0]["alpha"], 1)
        rows[0]["settled_at"] = 75
        self.assertFalse(walk_forward(rows))
        self.assertLess(paired_sign(rows), 0.001)
        values = [dict(p=0.04), dict(p=0.01), dict(p=None)]
        holm(values)
        self.assertEqual([r.get("holm_p") for r in values], [0.04, 0.02, None])

    def test_paired_sampling(self):
        self.assertEqual(choose_assets([market()], 1, T, True)["a"]["paired_asset"], "b")
        self.assertEqual(len(choose_assets([market()], 1, T)), 1)

    def test_matched_replay_and_future_evidence(self):
        rows = [
            dict(quote(t, i, asset=a, bid=0.46, ask=0.47), condition_id="c")
            for a in "ab"
            for i, t in enumerate([0, 15, 20, 35])
        ]
        signal = dict(
            asset_id="a", condition_id="c", source_at=T + 10, received_at=T + 16, whale_usd=6000
        )
        s = compare(rows, {"a": "b"}, [signal])["strategies"]
        self.assertEqual(s["paired_arb"]["closed"], 1)
        self.assertGreater(s["momentum"]["incremental_pnl_per_event"], 0)
        self.assertIsNone(s["whale_usd"]["incremental_pnl_per_event"])
        self.assertEqual(s["whale_usd"]["outcomes"], {"missing_signal": 1})
        self.assertEqual(s["imbalance"]["roi"], s["market"]["roi"])
        signal["received_at"] = T + 12
        self.assertEqual(compare(rows, {}, [signal])["strategies"]["whale_usd"]["closed"], 1)
        self.assertEqual(
            compare(rows[:-1], {"a": "b"}, [])["strategies"]["paired_arb"]["outcomes"],
            {"pair_exit_unmatched": 1},
        )
