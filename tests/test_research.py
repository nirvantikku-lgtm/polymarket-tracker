import json
import tempfile
import unittest
from pathlib import Path
from decimal import Decimal as D
from unittest.mock import patch
import main
from paper import Ledger
from research import PublicData, audit_market, simulate_buy, validate_book, wallet_exposure, grid_price
from decimal import ROUND_DOWN

T=1800000000
def market(**extra):
    m={"slug":"one","conditionId":"c1","outcomes":'["Team A","Team B"]',
       "clobTokenIds":'["a","b"]',"active":True,"closed":False,"description":"Team A wins",
       "resolutionSource":"official league","updatedAt":T,"outcomePrices":'["0.50","0.50"]',
       "events":[{"id":"event"}],"gameStartTime":T+7200,"feesEnabled":False,"orderMinSize":".10",
       "oneHourPriceChange":.1,"volume24hr":1000000,"liquidityNum":200000,"spread":.01}
    m.update(extra)
    return m

def book(at=T+5,**extra):
    b={"market":"c1","asset_id":"a","tick_size":".01","min_order_size":"1","timestamp":str(at*1000),
       "bids":[{"price":".49","size":"10"}],
       "asks":[{"price":".50","size":"1"},{"price":".51","size":"10"}]}
    b.update(extra)
    return b

def pick(**extra):
    p={"slug":"one","side":"Team A","side_index":0,"entry_price":.50,"stake":2,
       "ev":{"decision":"TRADE_CANDIDATE","model_prob_conservative":.60}}
    p.update(extra)
    return p

class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.dir=tempfile.TemporaryDirectory()
        self.ledger=Ledger(Path(self.dir.name)/"paper.sqlite3")
        self.ledger.init_account(100)

    def tearDown(self):
        self.ledger.db.close()
        self.dir.cleanup()

    def filled(self,at=T, **kwargs):
        m=kwargs.pop("m",market())
        p=kwargs.pop("p",pick())
        r,new=self.ledger.record(p,at,m)
        self.assertTrue(new)
        return self.ledger.fill(r["id"],m,kwargs.pop("b",book(at+5)),at+5,5,**kwargs)

    def test_fill_cash_and_settle_once(self):
        r=self.filled()
        self.assertEqual(r["status"],"filled",r["reason"])
        f=json.loads(r["fill"])
        self.assertLessEqual(D(f["total_cost"]),2)
        self.assertGreater(D(f["average_price"]),D(".50"))
        self.assertEqual(D(100)-D(f["total_cost"]),self.ledger.cash())
        api=PublicData(lambda _:{"data":[{"token_id":"a","condition_id":"c1","outcome":"Team A","resolved":True,"final_price":"1"}]})
        self.assertEqual(self.ledger.settle(api,T+100)["settled"],1)
        self.assertEqual(self.ledger.settle(api,T+101)["settled"],0)
        report=self.ledger.report()
        self.assertEqual(report["wins"],1)
        self.assertAlmostEqual(report["brier_score"],.16)
        self.assertEqual(report["unique_settled_events"],1)
        self.assertGreater(self.ledger.cash(),100)
        self.assertFalse(self.ledger.validate()["sample_milestone_met"])

    def test_price_is_not_settlement(self):
        r=self.filled()
        api=PublicData(lambda _:{"data":[{"token_id":"a","condition_id":"c1","outcome":"Team A","resolved":False,"final_price":"1","price":".999"}]})
        self.assertEqual(self.ledger.settle(api,T+50)["unresolved"],1)
        self.assertEqual(self.ledger.get(r["id"])["status"],"filled")

    def test_wrong_identity_not_settled(self):
        self.filled()
        api=PublicData(lambda _:{"data":[{"token_id":"wrong","condition_id":"c1","outcome":"Team A","resolved":True,"final_price":"1"}]})
        self.assertEqual(self.ledger.settle(api,T+50)["settled"],0)

    def test_fractional_payout_excluded_from_brier(self):
        self.filled()
        api=PublicData(lambda _:{"data":[{"token_id":"a","condition_id":"c1","outcome":"Team A","resolved":True,"final_price":"0.5"}]})
        self.ledger.settle(api,T+50)
        self.assertEqual(self.ledger.report()["binary_evaluation_n"],0)

    def test_dedup_and_correlated_event(self):
        first=self.filled()
        same,new=self.ledger.record(pick(),T+1,market())
        self.assertFalse(new)
        self.assertEqual(first["id"],same["id"])
        second=self.filled(T+301,m=market(updatedAt=T+301))
        self.assertEqual(second["status"],"rejected")
        self.assertIn("exposed",second["reason"])

    def test_unknown_fees_rejected(self):
        r=self.filled(m=market(feesEnabled=True))
        self.assertIn("fee schedule",r["reason"])
        self.assertEqual(self.ledger.cash(),100)

    def test_fee_assumption_and_cap(self):
        r=self.filled(m=market(feesEnabled=True),p=pick(stake=500),override_bps=100)
        self.assertEqual(r["status"],"filled",r["reason"])
        f=json.loads(r["fill"])
        self.assertGreater(D(f["fees"]),0)
        self.assertLessEqual(D(f["total_cost"]),2)
        self.assertIn("assumption",f["fee_source"])

    def test_minimum_notional_and_shares(self):
        r=self.filled(b=book(min_order_size="5"))
        self.assertEqual(r["status"],"rejected")
        self.assertIn("minimum",r["reason"])

    def test_delayed_wallet_quotes_only(self):
        self.filled()
        crossing={"asset_id":"a","condition_id":"c1","timestamp":T,"trigger_price":".48"}
        self.assertEqual(self.ledger.delayed_wallet_markouts([crossing],0)["observed"],1)
        self.assertEqual(self.ledger.delayed_wallet_markouts([crossing],5)["observed"],0)

    def test_quote_precedes_latency(self):
        self.assertIn("predates",self.filled(b=book(T+4))["reason"])

    def test_stale_book(self):
        self.assertIn("stale",self.filled(b=book(T-40))["reason"])

    def test_wrong_book(self):
        self.assertIn("identity",self.filled(b=book(asset_id="wrong"))["reason"])

    def test_missing_rules(self):
        r,new=self.ledger.record(pick(),T,market(resolutionSource=None))
        self.assertEqual(r["status"],"rejected")

    def test_repricing(self):
        r=self.filled(b=book(asks=[{"price":".52","size":"10"}]),p=pick(ev={"decision":"TRADE_CANDIDATE","model_prob_conservative":.521}))
        self.assertIn("re-priced",r["reason"])

    def test_markout_window_no_backfill(self):
        r=self.filled()
        clock=lambda:T+70
        api=PublicData(lambda _:book(T+70))
        self.assertEqual(self.ledger.sample(api,clock)["observations"],1)
        self.assertEqual(self.ledger.sample(api,clock)["observations"],0)
        clock=lambda:T+800
        self.ledger.sample(PublicData(lambda _:book(T+800)),clock)
        self.assertEqual([o["horizon"] for o in self.ledger.report()["rows"][0]["observations"]],["1m"])

    def test_no_trade_and_legacy_import(self):
        self.ledger.record(None,T)
        file=Path(self.dir.name)/"old.jsonl"
        file.write_text(json.dumps({"logged_at":"2026-12-27T12:00:00+00:00","pick":pick(),"decision":"TRADE_CANDIDATE"})+"\n")
        self.assertEqual(self.ledger.import_legacy(file)["imported"],1)
        self.assertEqual(self.ledger.import_legacy(file)["imported"],0)
        self.assertEqual(self.ledger.report()["simulated_fills"],0)
        self.assertEqual(self.ledger.report()["no_trade"],1)

class ResearchTests(unittest.TestCase):
    def test_v2_identity(self):
        m=market(version="v2",positionIds=["pa","pb"])
        self.assertEqual(audit_market(m,T)["asset_ids"],["pa","pb"])
        self.assertFalse(audit_market(market(version="v2"),T)["pass"])

    def test_tick_floor(self):
        self.assertEqual(grid_price(".519",".01",ROUND_DOWN),D(".51"))

    def test_depth(self):
        f=simulate_buy(book(),5,0,D(".50"),0)
        self.assertEqual(D(f["shares"]),1)
        self.assertEqual(D(f["total_cost"]),D(".5"))

    def test_net_exposure_dedup(self):
        first={"id":"1","proxy_wallet":"w","token_id":"a","condition_id":"c1","timestamp":T,"side":"BUY","price":".5","size":100}
        second=dict(first,id="2",side="SELL",size=80,timestamp=T+1)
        x=wallet_exposure([first,first,second],lambda s:"sports",40)
        self.assertEqual(x["unique_valid_trades"],2)
        self.assertEqual(x["positions"][0]["net_shares"],"20")
        self.assertEqual(len(x["accumulation_events"]),1)

    def test_legacy_price_not_settlement(self):
        r=main.paper_evaluate([{"decision":"TRADE_CANDIDATE","pick":pick()}],lambda _:market(outcomePrices=[".999",".001"]))
        self.assertEqual(r["calibration"],[])
        self.assertEqual(r["rows"][0]["status"],"legacy_observation")

    def test_cli_log_report(self):
        from contextlib import redirect_stdout
        import io
        with tempfile.TemporaryDirectory() as d, patch.object(main,"top_markets",return_value=[]),patch.object(main,"recent_trades",return_value=[]),redirect_stdout(io.StringIO()):
            args=["--db",str(Path(d)/"paper.sqlite3"),"--file",str(Path(d)/"paper.jsonl"),"--json"]
            self.assertEqual(main.main(["paper","log",*args]),0)
            self.assertEqual(main.main(["paper","report",*args]),0)

if __name__=="__main__":
    unittest.main()
