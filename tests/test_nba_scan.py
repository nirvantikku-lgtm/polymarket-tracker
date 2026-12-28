import unittest
from unittest.mock import Mock
from nba_scan import discover

T=1800000000
M=dict(sportsMarketType="moneyline",gameStartTime=T+1000,conditionId="c",
       outcomes=["A","B"],clobTokenIds=["a","b"],active=True,closed=False,
       updatedAt=T,outcomePrices=[.4,.6],description="rules",resolutionSource="league")

class Discovery(unittest.TestCase):
    def test_futures_first(self):
        first=dict(id="1",title="NBA: 2027 Champion",startDate=T+999,endDate=T+10000,
                   markets=[dict(gameStartTime=None,sportsMarketType=None)])
        get=Mock(side_effect=[dict(events=[first],next_cursor="a+b"),
                              dict(events=[dict(id="2",markets=[M,M])])])
        rows,stats=discover(get,T)
        self.assertEqual(stats["eligible"],1)
        self.assertEqual(rows[0]["events"][0]["id"],"2")
        self.assertIn("after_cursor=a%2Bb",get.call_args.args[0])

    def test_no_dates_guessed(self):
        event=dict(id="e",startTime=T+100,markets=[dict(M,gameStartTime=None),
                   dict(M,gameStartTime=T),dict(M,resolutionSource=None)])
        rows,stats=discover(Mock(return_value=dict(events=[event],next_cursor="x")),T)
        self.assertFalse(rows)
        self.assertEqual(stats["pages"],2)
        self.assertEqual(stats["missing resolution source"],2)

    def test_gamma_short_utc_offset_survives_capture_input(self):
        from research import epoch
        now=1798483981
        m=dict(M,updatedAt=now,gameStartTime="2027-01-10 23:00:00+00")
        rows,_=discover(Mock(return_value=dict(events=[dict(id="e",markets=[m])])),now)
        self.assertEqual(rows[0]["gameStartTime"],"2027-01-10 23:00:00+00:00")
        self.assertEqual(epoch(rows[0]["gameStartTime"]),epoch("2027-01-10T23:00:00Z"))
