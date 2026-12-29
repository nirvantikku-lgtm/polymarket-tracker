import json
import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import main
from paper import Ledger
from research import PublicData, fee_assumption, fee_amount, simulate_buy, book_features, levels
from validation import prospective_report
from test_research import T,market,book,pick

def mk(i,**changes):
    m=market(slug=f"m{i}",conditionId=f"c{i}",clobTokenIds=json.dumps([f"a{i}",f"b{i}"]),events=[{"id":f"e{i}"}])
    m.update(changes)
    return m

class MultiTests(unittest.TestCase):
    def test_failed_top_does_not_block_lower(self):
        top=mk(1,oneHourPriceChange=.2,liquidityNum=500000,volume24hr=10000000)
        lower=mk(2,oneHourPriceChange=.10,liquidityNum=200000,volume24hr=1000000)
        chosen,_,scores,n=main.multi_candidates([top,lower],[],100,T,set(),3)
        self.assertEqual([p["slug"] for p,m in chosen],["m2"])
        self.assertEqual(n,1)
        self.assertIn("no_chasing_abs_1h_move<=15pts",scores[0]["blockers"])

    def test_distinct_event_and_stale_metadata(self):
        rows=[mk(1),mk(2,events=[{"id":"e1"}]),mk(3,updatedAt=T-181),mk(4)]
        chosen,_,scores,_=main.multi_candidates(rows,[],100,T,{"e4"},3)
        self.assertEqual(len(chosen),1)
        self.assertIn("metadata older than 3 minutes",scores[2]["blockers"])
        self.assertIn("event already simulated",scores[3]["blockers"])

    def test_fresh_whale_prints(self):
        t={"timestamp":T-10,"id":"one"}
        self.assertEqual(main.fresh_trade_sample([t,t,{"timestamp":T-301,"id":"old"},{"timestamp":T+1,"id":"future"}],T),[t])

    def test_market_pagination(self):
        rows=[mk(i) for i in range(200)]
        with patch.object(main,"fetch",side_effect=[rows[:100],rows[100:]]) as f:
            self.assertEqual(len(main.top_markets(200)),200)
            self.assertIn("offset=100",f.call_args_list[1].args[0])

    def test_batch_books_public_data_only(self):
        with patch.object(main,"fetch",return_value=[book()]) as f:
            result=PublicData(main.fetch).books(["a"])
            self.assertIn("a",result)
            self.assertEqual(f.call_args.kwargs["method"],"POST")
            self.assertTrue(f.call_args.args[0].endswith("/books"))

    def test_fee_curve_symmetric(self):
        model,_=fee_assumption(market(feesEnabled=True,feeSchedule={"rate":".05","exponent":1,"takerOnly":True}))
        self.assertEqual(fee_amount(D(".5"),D(100),model),D("1.25"))
        self.assertEqual(fee_amount(D(".3"),D(100),model),fee_amount(D(".7"),D(100),model))
        f=simulate_buy(book(),2,model,D(".51"),0,0)
        self.assertLessEqual(D(f["total_cost"]),2)
        self.assertGreater(D(f["fees"]),0)

    def test_unsupported_curve_fails_closed(self):
        with self.assertRaises(ValueError):
            fee_assumption(market(feesEnabled=True,feeSchedule={"rate":".05","exponent":2,"takerOnly":True}))

    def test_book_metrics(self):
        b=book()
        f=book_features(levels(b,"bids"),levels(b,"asks"))
        self.assertEqual(D(f["spread"]),D(".01"))
        self.assertTrue(D(f["bid"])<=D(f["microprice"])<=D(f["ask"]))

class LedgerMultiTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.l=Ledger(Path(self.tmp.name)/"ledger.sqlite3"); self.l.init_account(100)
    def tearDown(self):
        self.l.db.close(); self.tmp.cleanup()

    def test_forecasts_stay_frozen_and_separate(self):
        m=mk(1)
        _,a,scores,_=main.multi_candidates([m],[],100,T,set(),3)
        p=scores[0]["pick"]
        self.assertEqual(self.l.add_forecasts("test",T,[(p,a["markets"][0])]),1)
        self.assertEqual(self.l.add_forecasts("test",T+60,[(dict(p,entry_price=.9),a["markets"][0])]),0)
        def response(_): return {"data":[{"token_id":"a1","condition_id":"c1","outcome":"Team A","resolved":True,"final_price":"1"}]}
        self.assertEqual(self.l.settle_forecasts(PublicData(response),T+100)["resolved"],1)
        self.assertEqual(self.l.report()["simulated_fills"],0)
        self.assertEqual(self.l.forecast_report()["cohorts"]["test"]["resolved_binary_events"],1)

    def test_book_shadow_independent_of_stale_momentum(self):
        m=mk(1,updatedAt=T-400)
        audit=main.coverage_report([m],T)
        api=PublicData(lambda *args,**kwargs:[book(T,market="c1",asset_id="a1")])
        with patch.object(main.time,"time",return_value=T):
            out=main.capture_book_forecasts(self.l,api,[m],audit)
        self.assertEqual(out["added"],1)
        self.assertEqual(self.l.report()["simulated_fills"],0)
        self.assertEqual(self.l.forecast_report()["forecasts"],1)

    def test_scan_counts_not_fill_counts(self):
        self.l.record_scan(T,T+1,"test","ok",{},{});self.l.record_scan(T+60,T+61,"test","error",{}, {})
        r=self.l.report()
        self.assertEqual((r["scan_runs"],r["successful_scans"],r["failed_scans"],r["simulated_fills"]),(2,1,1,0))

    def test_actual_spread_rejected(self):
        r,_=self.l.record(pick(),T,market())
        r=self.l.fill(r["id"],market(),book(bids=[{"price":".45","size":"10"}]),T+5,5)
        self.assertIn("spread",r["reason"])

    def test_one_event_even_after_settlement(self):
        r,_=self.l.record(pick(),T,market())
        self.assertEqual(self.l.fill(r["id"],market(),book(),T+5,5)["status"],"filled")
        api=PublicData(lambda _:{"data":[{"token_id":"a","condition_id":"c1","outcome":"Team A","resolved":True,"final_price":"1"}]})
        self.l.settle(api,T+100)
        r,_=self.l.record(pick(),T+301,market(updatedAt=T+301))
        self.assertIn("exposed",self.l.fill(r["id"],market(updatedAt=T+301),book(T+306),T+306,5)["reason"])

    def test_open_cap(self):
        for i in range(7):
            m=mk(i)
            p=pick(slug=m["slug"],stake=2)
            r,_=self.l.record(p,T,m)
            b=book(market=m["conditionId"],asset_id=f"a{i}")
            self.l.fill(r["id"],m,b,T+5,5)
        self.assertLessEqual(self.l.open_cost(),D(10))
        self.assertGreaterEqual(self.l.report()["simulated_fills"],5)

    def test_loop_uses_interval_and_finite_cycles(self):
        args=SimpleNamespace(interval_seconds=60,max_candidates=3,cycles=3,bankroll=100)
        sleeps=[]
        with patch.object(main,"execute_paper_cycle",return_value={"scanned":100}) as cycle,patch("builtins.print"):
            main.run_paper_loop(self.l,None,args,clock=lambda:0,sleep=sleeps.append)
        self.assertEqual(cycle.call_count,3)
        self.assertEqual(sleeps,[60,60])

class ValidationTests(unittest.TestCase):
    def test_never_train_on_late_resolution(self):
        rows=[{"event_id":str(i),"observed_at":i,"verified_at":i+1000,"probability":.6,"baseline":.5,"payout":"1"} for i in range(110)]
        h=prospective_report(rows)["holdout"]
        self.assertEqual(h["train"],0)
        self.assertEqual(h["status"],"insufficient_data")
    def test_fixed_grid_uses_early_labels(self):
        rows=[{"event_id":str(i),"observed_at":i,"verified_at":i+.1,"probability":.7,"baseline":.5,"payout":"1"} for i in range(110)]
        result=prospective_report(rows)
        self.assertEqual(result["holdout"]["status"],"research_only")
        self.assertEqual(result["holdout"]["alpha"],1)
        self.assertGreater(result["holdout"]["metrics"]["brier_skill"],0)

if __name__=="__main__": unittest.main()
