import sqlite3
import unittest
from unittest.mock import Mock
from nba16 import SCHEMA, scan, settle, report, audit_market
from nba_observe import SCHEMA as HISTORY

T=1800000000
class Bridge(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.history=sqlite3.connect(":memory:")
        for db,schema in [(self.db,SCHEMA),(self.history,HISTORY)]:
            db.row_factory=sqlite3.Row
            db.executescript(schema)
            self.addCleanup(db.close)
        self.m=dict(conditionId="c",outcomes=["Raptors","Pelicans"],clobTokenIds=["a","b"],
                    active=True,closed=False,description="rules",resolutionSource="league",
                    eventId="e",updatedAt=T,gameStartTime=T+900,outcomePrices=[.4,.6],
                    feesEnabled=False,orderMinSize=5)
        self.api=Mock()
        self.book=dict(market="c",asset_id="a",timestamp=T,bids=[dict(price=".49",size=50)],
                       asks=[dict(price=".51",size=50)],min_order_size=5)
        self.g=dict(id="g",sport_key="basketball_nba",home_team="Toronto Raptors",
                    away_team="New Orleans Pelicans",commence_time=T+900,
                    bookmakers=[dict(key=k,last_update=T,markets=[dict(key="h2h",
                    outcomes=[dict(name="Toronto Raptors",price=1.8),
                              dict(name="New Orleans Pelicans",price=2.1)])]) for k in "ABC"])

    def run_one(self,lag=5):
        self.api.book.side_effect=[self.book,dict(self.book,timestamp=T+lag)]
        return scan(self.db,self.history,[self.m],[self.g],self.api,
                    iter([T,T,T,T+5]).__next__,lambda _:None)

    def test_settlement(self):
        self.assertEqual(self.run_one()["simulated"],1)
        self.assertIsNone(report(self.db)["net_pnl"])
        self.api.final_payouts.return_value={"a":dict(payout="0")}
        settle(self.db,self.api,lambda:T+1000)
        self.assertEqual(report(self.db)["settled_cost_roi"],-1)

    def test_latency(self):
        self.assertEqual(self.run_one(4)["simulated"],0)
        self.assertEqual(tuple(self.db.execute("SELECT latency,reason FROM trial_log").fetchone()),(5,"latency"))

    def test_execution_starts_before_next_market(self):
        import threading
        started=threading.Event()
        def markets():
            yield self.m
            self.assertTrue(started.wait(timeout=2))
        def quote(asset):
            if started.is_set():
                return dict(self.book,timestamp=T+5)
            return self.book
        self.api.book.side_effect=quote
        result=scan(self.db,self.history,markets(),[self.g],self.api,
                    iter([T,T,T,T+5]).__next__,lambda _:started.set())
        self.assertEqual(result["simulated"],1)

    def test_immutable(self):
        self.run_one()
        self.assertEqual(self.run_one()["already_frozen"],1)

    def test_stale(self):
        self.book["timestamp"]=T-31
        self.assertEqual(self.run_one()["enrolled"],0)

    def test_unknown_fee(self):
        del self.m["feesEnabled"]
        self.assertEqual(self.run_one()["simulated"],0)

    def test_reversal(self):
        self.history.execute("INSERT INTO history VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
           ("e","c","a","Raptors",audit_market(self.m,T)["rules_hash"],T+900,T-3610,T-3605,T-3610,".39",".41","[]"))
        self.run_one()
        self.assertAlmostEqual(self.db.execute("SELECT reversal FROM predictions").fetchone()[0],.45)

    def test_stale_provider(self):
        for b in self.g["bookmakers"]: b["last_update"]=T-130
        self.assertEqual(self.run_one()["enrolled"],0)
