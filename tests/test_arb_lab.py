import tempfile
import unittest
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import Mock

from arb_lab import Journal,check_pair,pair_value,report,scan,trial,exact_fill,later_pair
from research import audit_market
from test_research import T,market,book

def m(**kwargs):
    return market(**dict({"orderMinSize":"5"},**kwargs))

def b(asset,ts,ask=".45",bid=".44",depth="100",**kw):
    return book(ts,**dict({"asset_id":asset,"min_order_size":"5",
        "asks":[{"price":ask,"size":depth}],"bids":[{"price":bid,"size":"100"}]},**kw))

def pair(ts,ask_a=".45",ask_b=".45"):
    return {"a":b("a",ts,ask_a),"b":b("b",ts,ask_b)}

class ArbTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.j=Journal(Path(self.tmp.name)/"arb.db")
        self.m=m(); self.a=audit_market(self.m,T)
        self.now=T; self.api=Mock()
    def tearDown(self):
        self.j.db.close();self.tmp.cleanup()
    def clock(self): return self.now
    def sleep(self,t): self.now+=t
    def pair_at(self,*args):
        return pair(self.now)
    def signal(self):
        p=check_pair(self.a,pair(T),T)
        value=pair_value(self.m,p)
        qid=self.j.observe(self.a,T,"a","opportunity",value["projected_net"],{})
        return qid,value,p
    def test_fees_and_fixed_equal_quantity(self):
        p=check_pair(self.a,pair(T),T)
        v=pair_value(self.m,p)
        self.assertEqual(D(v["cost"]),D("22.50"))
        self.assertAlmostEqual(float(v["projected_net"]),2.4)
        self.assertTrue(v["passes"])
        self.assertEqual([D(x["shares"]) for x in v["fills"]],[25,25])
        fee_market=m(feesEnabled=True,feeSchedule={"rate":".05","exponent":1,"takerOnly":True})
        near=check_pair(self.a,pair(T,".49",".49"),T)
        self.assertFalse(pair_value(fee_market,near)["passes"])
    def test_unknown_fee_and_minimums_fail(self):
        p=check_pair(self.a,pair(T),T)
        with self.assertRaises(ValueError): pair_value(m(feesEnabled=True),p)
        with self.assertRaises(ValueError): pair_value(m(orderMinSize="20"),p)
    def test_identity_skew_and_timestamp(self):
        for raw in ({"a":b("a",T),"b":b("bad",T)}, {"a":b("a",T),"b":b("b",T-3)}, {"a":b("a",T-6),"b":b("b",T-6)}):
            with self.assertRaises(ValueError): check_pair(self.a,raw,T)
        with self.assertRaises(ValueError): check_pair(self.a,pair(T),T+1,T+1)
    def test_full_depth_price_cap(self):
        f=exact_fill([(D(".2"),D(10)),(D(".3"),D(15))],25,{"kind":"flat","rate":"0"},D(".3"))
        self.assertEqual(D(f["notional"]),D("6.5"))
        with self.assertRaises(ValueError): exact_fill([(D(".2"),D(10)),(D(".3"),D(15))],25,{"kind":"flat","rate":"0"},D(".2"))
    def test_pair_success_not_realized(self):
        id,v,p=self.signal(); self.api.books.side_effect=self.pair_at
        self.assertEqual(trial(self.j,id,self.m,self.a,v,p,self.api,lambda _:self.m,clock=self.clock,sleep=self.sleep),"paired_unsettled")
        d=report(self.j)
        self.assertEqual(d["simulated_unwind_pnl"],"0")
        self.assertAlmostEqual(float(d["projected_unsettled_pair_net"]),2.4)
    def test_second_leg_failed_then_later_unwind(self):
        id,v,p=self.signal()
        self.api.books.side_effect=lambda _:pair(self.now) if self.now<T+10 else pair(self.now,".45",".60")
        self.api.book.side_effect=lambda _:b("a",self.now,".42",".41")
        self.assertEqual(trial(self.j,id,self.m,self.a,v,p,self.api,lambda _:self.m,clock=self.clock,sleep=self.sleep),"unwound")
        d=report(self.j)
        self.assertLess(D(d["simulated_unwind_pnl"]),0)
        self.assertEqual(d["projected_unsettled_pair_net"],"0")
        self.assertEqual(self.now,T+15)
    def test_unpriced_residual_visible(self):
        id,v,p=self.signal()
        self.api.books.side_effect=lambda _:pair(self.now) if self.now<T+10 else pair(self.now,".45",".60")
        self.api.book.side_effect=lambda _:b("a",T)
        self.assertEqual(trial(self.j,id,self.m,self.a,v,p,self.api,lambda _:self.m,clock=self.clock,sleep=self.sleep),"residual_unpriced")
        self.assertGreater(D(report(self.j)["unpriced_first_leg_cost"]),0)
    def test_retry_stale_pair_not_backfilled(self):
        self.api.books.side_effect=lambda _:pair(T) if self.now<T+6 else pair(self.now)
        result=later_pair(self.api,self.a,T+5,self.clock,self.sleep)
        self.assertEqual(result[0]["timestamp"],T+6)
        self.assertEqual(self.api.books.call_count,2)
    def test_scan_deduplicates_exact_source_pair(self):
        self.api.books.return_value=pair(T)
        r=scan(self.j,self.api,[self.m],lambda _:self.m,max_trials=0,clock=self.clock,sleep=self.sleep)
        self.assertEqual(r["opportunities"],1)
        r=scan(self.j,self.api,[self.m],lambda _:self.m,max_trials=0,clock=self.clock,sleep=self.sleep)
        self.assertEqual(r["opportunities"],0)
        self.assertEqual(report(self.j)["paired_observations"],{"opportunity":1})
    def test_price_decay_before_first_leg(self):
        id,v,p=self.signal(); self.api.books.side_effect=lambda _:pair(self.now,".45",".56")
        self.assertEqual(trial(self.j,id,self.m,self.a,v,p,self.api,lambda _:self.m,clock=self.clock,sleep=self.sleep),"no_first_fill")
        self.assertEqual(report(self.j)["unpriced_first_leg_cost"],"0")
