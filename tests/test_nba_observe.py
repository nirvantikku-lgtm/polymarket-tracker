import sqlite3
import unittest
from unittest.mock import Mock
from nba_observe import SCHEMA, collect, report, settle, audit_market

T=1800000000

class Observations(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory=sqlite3.Row
        self.db.executescript(SCHEMA)
        self.m=dict(conditionId="c",outcomes=["A","B"],clobTokenIds=["a","b"],
                    active=True,closed=False,description="rules",resolutionSource="league",
                    eventId="e",updatedAt=T,gameStartTime=T+900,outcomePrices=[.4,.6],
                    oneHourPriceChange=.08)
        self.api=Mock()
        self.book=dict(market="c",asset_id="a",timestamp=T,bids=[dict(price=".49",size=5)],
                       asks=[dict(price=".51",size=5)])
        self.api.books.return_value={"a":self.book}
        self.odds=[dict(condition_id="c",asset_id="a",opposing_asset_id="b",match_verified="true",
                   rules_hash=audit_market(self.m,T)["rules_hash"],source_at=T-2,observed_at=T,
                   bookmaker=g,bookmaker_group=g,decimal_odds_a=1.8,decimal_odds_b=2.1) for g in "XYZ"]

    def scan(self):
        return collect(self.db,self.api,[self.m],self.odds,lambda:T)

    def test_flags(self):
        self.book["timestamp"]=T-200
        self.book["asks"][0]["price"]=".6"
        self.m["updatedAt"]=T-500
        s=self.scan()
        self.assertEqual([s[k] for k in ("stale_book","old_metadata","wide_spread","saved","new_pairs")],[1,1,1,1,0])

    def test_time(self):
        for t in (None,T+1):
            self.book["timestamp"]=t
            self.assertEqual(self.scan()["saved"],0)

    def test_identity(self):
        self.book["market"]="x"
        self.assertEqual(self.scan()["saved"],0)

    def test_cross(self):
        self.book["asks"][0]["price"]=".4"
        self.assertEqual(self.scan()["saved"],0)

    def test_no_backfill(self):
        collect(self.db,self.api,[self.m],clock=lambda:T)
        self.assertEqual(self.scan()["repeat"],1)
        self.assertEqual(report(self.db)["frozen_pairs"],0)

    def test_settle(self):
        self.assertEqual(self.scan()["new_pairs"],1)
        self.api.final_payouts.return_value={"a":dict(payout="1")}
        settle(self.db,self.api,lambda:T+1000)
        self.assertEqual(report(self.db)["matched"]["reversal"]["n"],1)

    def test_no_change(self):
        del self.m["oneHourPriceChange"]
        self.assertEqual(self.scan()["new_pairs"],1)
