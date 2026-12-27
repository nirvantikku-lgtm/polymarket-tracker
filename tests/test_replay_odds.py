import json
import unittest
from unittest.mock import patch
from test_research import T, market, book
from research import audit_market
from replay import replay_rows
from odds import devig, consensus, compare_external, STRATEGY

def quote(t, seq, segment=1, bid=.49, ask=.50, imbalance=.7, event="event", asset="a"):
    b=book(T+t, asset_id=asset, bids=[{"price":str(bid),"size":"100"}],
           asks=[{"price":str(ask),"size":"100"}])
    return dict(id=seq,event_id=event,asset_id=asset,publisher_epoch="epoch",segment=segment,
                seq=seq,sampled_at=T+t,received_at=T+t,source_at=T+t,
                bid=bid,ask=ask,imbalance=imbalance,raw_book=json.dumps(b))

class ReplayTests(unittest.TestCase):
    def test_only_later_quotes_and_realized_cost(self):
        rows=[quote(0,1),quote(4,2),quote(5,3),quote(20,4,bid=.51,ask=.52)]
        r=replay_rows(rows,"control",fee_bps=0)
        self.assertEqual(r["closed_round_trips"],1)
        self.assertEqual(r["rows"][0]["entry_at"],T+5)
        self.assertAlmostEqual(float(r["closed_realized_pnl"]),.04)
        self.assertLess(float(replay_rows(rows,"control",fee_bps=200)["closed_realized_pnl"]),0)

    def test_missing_later_quote(self):
        r=replay_rows([quote(0,1),quote(4,2)],"control")
        self.assertEqual(r["outcomes"],{"entry_missing":1})

    def test_no_cross_segment_exit(self):
        r=replay_rows([quote(0,1),quote(5,2),quote(20,3,segment=2)],"control")
        self.assertEqual(r["outcomes"],{"exit_missing":1})
        self.assertGreater(float(r["unpriced_entry_cost"]),0)

    def test_first_signal_is_not_replaced_after_failure(self):
        r=replay_rows([quote(0,1),quote(50,2),quote(55,3),quote(70,4)],"control")
        self.assertEqual(r["outcomes"],{"entry_missing":1})

    def test_imbalance_separate_control(self):
        rows=[quote(0,1,imbalance=.59),quote(5,2,imbalance=.59)]
        self.assertEqual(replay_rows(rows,"imbalance")["anchors"],0)
        self.assertEqual(replay_rows(rows,"control")["anchors"],1)

class OddsTests(unittest.TestCase):
    def setUp(self):
        self.audit=audit_market(market(),T)
    def quotes(self,**kw):
        base=dict(condition_id="c1",asset_id="a",opposing_asset_id="b",rules_hash=self.audit["rules_hash"],
                  source_at=str(T-10),observed_at=str(T-5),decimal_odds_a="1.8",decimal_odds_b="2.0",match_verified="true")
        return [dict(base,bookmaker=f"book{i}",bookmaker_group=f"group{i}",**kw) for i in range(3)]
    def test_devig(self):
        self.assertAlmostEqual(devig(2,2)["power"],.5)
        self.assertAlmostEqual(devig(1.8,2)["multiplicative"],2/3.8)
        with self.assertRaises(ValueError): devig(1.1,1.1)
    def test_consensus_requires_distinct_groups(self):
        rows=self.quotes()
        self.assertEqual(consensus(self.audit,rows,T)["status"],"forecast")
        rows[2]["bookmaker_group"]=rows[1]["bookmaker_group"]
        self.assertEqual(consensus(self.audit,rows,T)["status"],"rejected")
    def test_future_or_wrong_rules(self):
        for field,value in [("source_at",str(T+1)),("rules_hash","wrong"),("opposing_asset_id","wrong"),("match_verified","false")]:
            rows=self.quotes(); rows[1][field]=value
            self.assertEqual(consensus(self.audit,rows,T)["status"],"rejected")
    def test_dispersion_rejected(self):
        rows=self.quotes()
        rows[0].update(decimal_odds_a="1.25",decimal_odds_b="4")
        self.assertIn("dispersion",consensus(self.audit,rows,T)["reason"])
    def test_freeze_once_and_preserve_baseline(self):
        import tempfile
        from pathlib import Path
        from paper import Ledger
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as tmp:
            ledger=Ledger(Path(tmp)/"test.db")
            try:
                api=Mock()
                api.books.return_value={"a":book(T)}
                with patch("odds.time.time",return_value=T), patch("research.time.time",return_value=T):
                    a=compare_external(ledger,api,[market()],self.quotes())
                    self.assertEqual(a["frozen"],1,a)
                    self.assertEqual(compare_external(ledger,api,[market()],self.quotes())["frozen"],0)
                saved=ledger.db.execute("SELECT * FROM shadow_forecasts WHERE strategy=?",(STRATEGY,)).fetchone()
                self.assertAlmostEqual(saved["baseline"],.495)
                self.assertAlmostEqual(saved["probability"],2/3.8)
            finally:
                ledger.db.close()
