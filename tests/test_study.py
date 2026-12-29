import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from paper import Ledger
from study import DAY, start_study, study_reports, MIN_BINARY
from test_research import T

class StudyTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.l=Ledger(Path(self.tmp.name)/"study.sqlite")
    def tearDown(self):
        self.l.db.close(); self.tmp.cleanup()
    def add(self,i,at,y="1",verified=None,p=.75,baseline=.5,strategy="test"):
        self.l.db.execute("""INSERT INTO shadow_forecasts
          (strategy,event_id,condition_id,asset_id,outcome,observed_at,probability,baseline,payload,payout,verified_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?)""",(strategy,str(i),str(i),str(i),"YES",at,p,baseline,"{}",y,verified))
    def start(self,**kwargs):
        return start_study(self.l,"test",days=14,followup=7,now=T,**kwargs)
    def report(self,t):
        return study_reports(self.l,"test",now=t)["studies"][0]
    def test_locked_and_no_interim_metrics(self):
        self.start(); self.add(1,T+1,verified=T+2)
        r=self.report(T+3)
        self.assertTrue(r["metrics_locked"]); self.assertEqual(r["enrolled"],1)
        self.assertNotIn("metrics",r)
        self.assertEqual(self.l.forecast_report()["locked_forecasts"],1)
        self.assertNotIn("test",self.l.forecast_report()["cohorts"])
        with self.assertRaises(ValueError): self.start()
        with self.assertRaises(sqlite3.IntegrityError):
            self.l.db.execute("UPDATE forecast_studies SET alpha=0")
        with self.assertRaises(sqlite3.IntegrityError):
            self.l.db.execute("UPDATE shadow_forecasts SET probability=.9")
    def test_fixed_time_and_nonbinary_coverage(self):
        self.add("old",T-10,verified=T-1)
        self.start()
        self.add("good",T,verified=T+DAY)
        self.add("late",T+1,verified=T+22*DAY)
        self.add("fractional",T+2,y=".5",verified=T+DAY)
        self.add("unknown",T+3,y=None,verified=None)
        self.add("outside",T+14*DAY,verified=T+15*DAY)
        r=self.report(T+21*DAY)
        self.assertEqual((r["enrolled"],r["binary_resolved"],r["fractional_payouts"],r["unresolved_or_late"]),(4,1,1,2))
        self.assertEqual(r["status"],"insufficient_evidence")
        self.assertAlmostEqual(r["binary_coverage"],.25)
        self.l.db.execute("UPDATE shadow_forecasts SET payout='1',verified_at=? WHERE event_id='unknown'",(T+22*DAY,))
        self.assertEqual(self.report(T+30*DAY),r)
    def test_training_ignores_labels_verified_after_registration(self):
        for i in range(100):
            self.add(i,T-2*DAY,verified=T+1)
        with self.assertRaises(ValueError): self.start(mode="shrink")
        # Earlier labels eligible; future labels never choose alpha.
        for i in range(100,200):
            self.add(i,T-2*DAY,verified=T-1)
        self.assertEqual(self.start(mode="shrink")["specification"]["training_n"],100)
    def test_day_block_positive_not_authorization(self):
        self.start()
        for i in range(MIN_BINARY+12):
            at=T+(i%14)*DAY+1
            self.add(i,at,verified=at+10)
        r=self.report(T+21*DAY)
        self.assertEqual(r["status"],"positive_research_evidence")
        self.assertLess(r["paired_brier_gap_day_block_95pct"][1],0)
        self.assertEqual(r["specification"]["promotion"],"none; research only")
    def test_bad_predictions_do_not_pass(self):
        self.start()
        for i in range(112):
            at=T+(i%14)*DAY+1
            self.add(i,at,verified=at+10,y="0")
        self.assertEqual(self.report(T+21*DAY)["status"],"no_clear_improvement")
    def test_final_study_cannot_be_reopened(self):
        self.start(); self.report(T+21*DAY)
        with self.assertRaises(sqlite3.IntegrityError):
            self.l.db.execute("UPDATE forecast_studies SET final_report=NULL")
        with self.assertRaises(sqlite3.IntegrityError):
            self.l.db.execute("DELETE FROM forecast_studies")
