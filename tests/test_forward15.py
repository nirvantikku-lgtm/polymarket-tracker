import tempfile
import unittest
from unittest.mock import Mock
from forward15 import connect, capture, settle, report, audit_market

T=1800000000

class Forward(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db=connect(tmp.name)
        self.addCleanup(self.db.close)
        self.m=dict(conditionId="c", outcomes=["A","B"], clobTokenIds=["a","b"],
                    description="rules",resolutionSource="league",active=True,closed=False,
                    events=[dict(id="e")],outcomePrices=[.5,.5],gameStartTime=T+900,
                    updatedAt=T,oneHourPriceChange=.1)
        self.api=Mock()
        self.book=dict(asset_id="a",market="c",timestamp=T,bids=[dict(price=".49",size=10)],
                       asks=[dict(price=".51",size=10)])
        self.api.book.return_value=self.book
        self.odds=[dict(condition_id="c",asset_id="a",opposing_asset_id="b",match_verified="true",
                   rules_hash=audit_market(self.m,T)["rules_hash"],source_at=T-1,observed_at=T,
                   bookmaker=g,bookmaker_group=g,decimal_odds_a=1.8,decimal_odds_b=2.1) for g in "XYZ"]

    def scan(self,t=T):
        return capture(self.db,[self.m],self.api,self.odds,lambda:t)

    def row(self):
        return self.db.execute("SELECT * FROM predictions").fetchone()

    def test_matched(self):
        self.scan()
        r=self.row()
        self.assertAlmostEqual(r["external"],2.1/3.9)
        self.assertAlmostEqual(r["momentum"],.54)
        self.assertAlmostEqual(r["reversal"],.46)

    def test_no_backfill(self):
        self.odds[0]["observed_at"]=T+1
        self.scan()
        self.scan(T+2)
        self.assertIsNone(self.row()["external"])
        self.assertEqual(report(self.db)["enrolled"],1)

    def test_duplicate(self):
        self.odds[0]["bookmaker"]="Y"
        self.scan()
        self.assertIsNone(self.row()["external"])

    def test_future(self):
        self.book["timestamp"]=T+1
        self.scan()
        self.assertIsNone(self.row())

    def test_proxy(self):
        self.scan()
        self.book["timestamp"]=T+700
        self.m["description"]="changed"
        self.scan(T+700)
        self.assertIsNone(self.row()["close_at"])
        self.m["description"]="rules"
        self.scan(T+700)
        self.assertEqual(self.row()["close_at"],T+700)

    def test_settlement(self):
        self.scan()
        self.api.final_payouts.return_value={"a":dict(payout="1")}
        settle(self.db,self.api,lambda:T+950)
        r=report(self.db)
        self.assertAlmostEqual(r["sportsbook_matched"]["momentum"]["brier"],.46**2)
        self.assertEqual(r["walk_forward"]["blend"]["n"],0)

    def test_training_boundary(self):
        for i in range(51):
            self.db.execute("""INSERT INTO predictions
               (event,mid,external,momentum,reversal,frozen,payout,verified)
               VALUES(?,.5,.6,.54,.46,?,1,?)""",(str(i),T+i,T+i+1))
        self.assertEqual(report(self.db)["walk_forward"]["blend"]["n"],0)
        self.db.execute("UPDATE predictions SET frozen=? WHERE event='50'",(T+51,))
        self.assertEqual(report(self.db)["walk_forward"]["blend"]["n"],1)

    def test_missing_change_is_not_zero(self):
        del self.m["oneHourPriceChange"]
        self.assertEqual(self.scan(), {"evaluated":1,"enrolled":0,"missing_hourly_change":1})
        self.api.book.assert_not_called()

    def test_invalid_change(self):
        self.m["oneHourPriceChange"]="nan"
        self.assertEqual(self.scan(), {"evaluated":1,"enrolled":0,"invalid_hourly_change":1})

    def test_stale_book_reason(self):
        self.book["timestamp"]=T-31
        self.assertEqual(self.scan(), {"evaluated":1,"enrolled":0,"stale or missing order-book timestamp":1})

    def test_wide_spread(self):
        self.book["asks"][0]["price"]=".54"
        self.assertEqual(self.scan()["spread_over_3pts"],1)

    def test_full_game_list(self):
        markets=[dict(self.m,events=[dict(id=str(i))],conditionId=str(i)) for i in range(112)]
        for m in markets[:-1]:
            m.pop("oneHourPriceChange")
        self.book["market"]="111"
        stats=capture(self.db,markets,self.api,self.odds,lambda:T)
        self.assertEqual(stats["evaluated"],112)
        self.assertEqual(stats["enrolled"],1)
