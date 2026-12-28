import sqlite3
import unittest
from unittest.mock import Mock
from nba_baseline import SCHEMA, scan, report, audit_market

T=1800000000

class Baseline(unittest.TestCase):
    def setUp(self):
        self.db=sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.row_factory=sqlite3.Row
        self.db.executescript(SCHEMA)
        self.m=dict(conditionId="c",outcomes=["A","B"],clobTokenIds=["a","b"],
                    active=True,closed=False,description="rules",resolutionSource="league",
                    eventId="e",updatedAt=T,gameStartTime=T+900,outcomePrices=[.5,.5])
        self.api=Mock()
        self.book=dict(market="c",asset_id="a",timestamp=T,bids=[dict(price=".49",size=5)],
                       asks=[dict(price=".51",size=5)])
        self.api.books.return_value={"a":self.book}

    def run_scan(self,odds=()):
        return scan(self.db,[self.m],self.api,odds,lambda:T)

    def test_no_change_required(self):
        self.assertEqual(self.run_scan()["new_quotes"],1)
        self.assertEqual(self.run_scan()["duplicate_snapshot"],1)
        self.assertEqual(report(self.db)["pairs"],0)

    def test_stale(self):
        self.book["timestamp"]=T-31
        self.assertEqual(self.run_scan()["new_quotes"],0)

    def test_wide(self):
        self.book["asks"][0]["price"]=".55"
        self.assertEqual(self.run_scan()["wide_spread"],1)

    def test_pair(self):
        odds=[dict(condition_id="c",asset_id="a",opposing_asset_id="b",match_verified="true",
                   rules_hash=audit_market(self.m,T)["rules_hash"],source_at=T-2,observed_at=T,
                   bookmaker=g,bookmaker_group=g,decimal_odds_a=1.8,decimal_odds_b=2.1) for g in "XYZ"]
        self.book["timestamp"]=T-1
        self.run_scan()
        self.assertEqual(self.run_scan(odds)["new_pairs"],0)
        self.book["timestamp"]=T
        self.assertEqual(self.run_scan(odds)["new_pairs"],1)
        self.assertEqual(report(self.db)["quote_history"],2)
