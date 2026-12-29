import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from strategy_audit import audit


def _create_db(path, rows, *, study=None, observations=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE account(id INTEGER PRIMARY KEY, initial_cash TEXT);
        INSERT INTO account VALUES(1,'500');
        CREATE TABLE signals(
            id INTEGER PRIMARY KEY, status TEXT, decision TEXT, reason TEXT,
            event_id TEXT, condition_id TEXT, asset_id TEXT, outcome TEXT,
            probability REAL, baseline REAL, fill TEXT, payout TEXT, settled_at REAL,
            model_version TEXT, payload TEXT, observed_at REAL
        );
        CREATE TABLE observations(signal_id INTEGER,horizon TEXT,observed_at REAL,mid TEXT,bid TEXT,exit_value TEXT);
        CREATE TABLE forecast_studies(strategy TEXT,created_at REAL,enroll_until REAL,evaluate_at REAL,final_report TEXT);
        """)
        for ix, row in enumerate(rows, 1):
            pick={"slug":row["market"],"question":row.get("question",row["market"]),
                  "side":row["side"],"entry_price":row["entry"],"change_1h":row.get("momentum",0.03),
                  "ev":{"ev_per_dollar":row.get("ev",0.04)}}
            fill={"total_cost":str(row["cost"]),"shares":str(row.get("shares",10)),
                  "average_price":str(row["entry"]),"fees":str(row.get("fees",0.1)),
                  "slippage_vs_signal_points":str(row.get("slippage",0.5)),
                  "book_features":{"spread":str(row.get("spread",0.01))}}
            db.execute("""INSERT INTO signals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (ix,"settled" if row.get("payout") is not None else "filled","TRADE_CANDIDATE",None,
                 row["event_id"],"condition-"+row["market"],"asset-"+row["market"],row["side"],
                 row.get("probability",0.6),row.get("baseline",0.5),json.dumps(fill),
                 str(row["payout"]) if row.get("payout") is not None else None,
                 row.get("settled_at",1800000000) if row.get("payout") is not None else None,
                 row.get("model_version","test-model"),json.dumps({"pick":pick}),row.get("observed_at",1799999000)))
        if study:
            db.execute("INSERT INTO forecast_studies VALUES(?,?,?,?,?)",study)
        if observations:
            for item in observations:
                db.execute("INSERT INTO observations VALUES(?,?,?,?,?,?)",item)


class StrategyAuditTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        (self.root/"lab").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_read_only_matched_comparison_fees_and_deterministic_bootstrap(self):
        moderate=[
            {"event_id":"e1","market":"m1","side":"Yes","entry":0.4,"cost":4.1,"payout":1,"probability":0.7,"baseline":0.5,"fees":0.1},
            {"event_id":"e2","market":"m2","side":"No","entry":0.6,"cost":6.2,"payout":0,"probability":0.4,"baseline":0.5,"fees":0.2},
            {"event_id":"e3","market":"m3","side":"Yes","entry":0.3,"cost":3.1,"payout":1,"probability":0.7,"baseline":0.5,"fees":0.1},
        ]
        experimental=[
            {"event_id":"e1","market":"m1","side":"Yes","entry":0.4,"cost":4.2,"payout":1,"probability":0.65,"baseline":0.5},
            {"event_id":"e2","market":"m2","side":"Yes","entry":0.6,"cost":6.1,"payout":0,"probability":0.55,"baseline":0.5},
            {"event_id":"e4","market":"m4","side":"No","entry":0.7,"cost":7.2,"payout":1,"probability":0.4,"baseline":0.5},
        ]
        control=[
            {"event_id":"e1","market":"m1","side":"No","entry":0.5,"cost":5.1,"payout":0,"probability":0.5,"baseline":0.5},
            {"event_id":"e2","market":"m2","side":"Yes","entry":0.5,"cost":5.1,"payout":0,"probability":0.5,"baseline":0.5},
        ]
        paths={"moderate":self.root/"lab/lab-moderate.sqlite3",
               "experimental":self.root/"lab/lab-experimental.sqlite3",
               "control":self.root/"lab/lab-control.sqlite3"}
        for n,rs in (("moderate",moderate),("experimental",experimental),("control",control)):
            _create_db(paths[n],rs)
        before={k:v.read_bytes() for k,v in paths.items()}
        first=audit(self.root,now=1800000010,bootstrap_draws=250)
        second=audit(self.root,now=1800000010,bootstrap_draws=250)
        self.assertEqual(first["portfolios"]["Moderate"]["event_bootstrap_realized_roi_ci95"],
                         second["portfolios"]["Moderate"]["event_bootstrap_realized_roi_ci95"])
        compare=first["comparisons"]["Moderate_vs_Experimental"]
        self.assertEqual(compare["shared_markets"],2)
        self.assertEqual(compare["same_side"],1)
        self.assertEqual(first["comparisons"]["Moderate_vs_Control"]["different_side"],2)
        self.assertGreater(first["portfolios"]["Moderate"]["total_fees"],0)
        self.assertIsNotNone(first["portfolios"]["Moderate"]["model_brier"])
        self.assertIsNotNone(first["portfolios"]["Moderate"]["model_log_loss"])
        self.assertTrue(first["portfolios"]["Moderate"]["warnings"])
        self.assertEqual(before,{k:v.read_bytes() for k,v in paths.items()})

    def test_locked_study_labels_are_not_reported_and_closing_proxy_marks_missing(self):
        rows=[{"event_id":"e1","market":"m1","side":"Yes","entry":0.4,"cost":4.1,"payout":1,"probability":0.7,"baseline":0.5}]
        path=self.root/"paper.sqlite3"
        _create_db(path,rows,study=("v0.5-book-microprice-shadow",1799990000,1801000000,1802000000,None))
        result=audit(self.root,now=1800000000,bootstrap_draws=100)
        self.assertEqual(result["locked_studies"],[{"strategy":"v0.5-book-microprice-shadow","status":"metrics_locked","metrics_locked":True}])
        self.assertEqual(result["closing_line_proxy"]["Paper"]["missing"],1)
        self.assertIn("missing_pre_event_quote",result["closing_line_proxy"]["Paper"]["rows"][0]["status"])

    def test_missing_database_and_small_sample_warning(self):
        result=audit(self.root,now=1800000000,bootstrap_draws=100)
        self.assertEqual(result["portfolios"]["Moderate"]["status"],"missing_database")
        self.assertTrue(result["portfolios"]["Moderate"]["warnings"])
        self.assertIsNone(result["portfolios"]["Moderate"]["event_bootstrap_realized_roi_ci95"])

    def test_breakdowns_by_category_price_spread_momentum_and_ev(self):
        rows=[
            {"event_id":"e1","market":"nba-lal-bos","side":"Lakers","entry":0.4,"cost":4.1,"payout":1,"probability":0.7,"baseline":0.5,"momentum":0.08,"spread":0.01,"ev":0.08},
            {"event_id":"e2","market":"bitcoin-above","side":"Yes","entry":0.7,"cost":7.1,"payout":0,"probability":0.4,"baseline":0.5,"momentum":-0.03,"spread":0.02,"ev":-0.01},
        ]
        _create_db(self.root/"lab/lab-moderate.sqlite3",rows)
        result=audit(self.root,now=1800000000,bootstrap_draws=100)["portfolios"]["Moderate"]
        self.assertIn("sports",result["by_category"])
        self.assertIn("crypto",result["by_category"])
        self.assertIn("40-50%",result["by_entry_price"])
        self.assertIn("0.010",result["by_spread"])
        self.assertIn("positive",result["by_momentum"])
        self.assertIn("5%+",result["by_predicted_ev"])


if __name__=="__main__":
    unittest.main()
