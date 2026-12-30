import tempfile
import unittest
from contextlib import ExitStack
from decimal import Decimal as D
from unittest.mock import Mock
from test_research import T,market,book,pick
from paper import Ledger
from research import audit_market
from lab import make_pick, market_side, trade_budget, run_cycle, open_ledgers, report
from lab_profiles import PROFILES

def high_min_market(**extra):
    return market(**dict({"orderMinSize":"5","oneHourPriceChange":.08},**extra))
def deep_book(at=T,asset="a",**extra):
    return book(at,**dict({"asset_id":asset,"min_order_size":"5",
             "bids":[{"price":".49","size":"100"}],"asks":[{"price":".50","size":"100"}]},**extra))

class LabTests(unittest.TestCase):
    def test_min_notional_exposes_problem(self):
        m=high_min_market(); a=audit_market(m,T)
        with self.assertRaises(ValueError): make_pick(m,a,"experimental",0,deep_book(),T,D(2))
        p=make_pick(m,a,"experimental",0,deep_book(),T,D(6))
        self.assertGreater(p["ev"]["ev_per_dollar"],.005)
    def test_separate_floors_and_control(self):
        m=high_min_market(oneHourPriceChange=.036); a=audit_market(m,T)
        with self.assertRaises(ValueError): make_pick(m,a,"moderate",0,deep_book(),T,D(6))
        self.assertGreater(make_pick(m,a,"experimental",0,deep_book(),T,D(6))["ev"]["ev_per_dollar"],.005)
        idx=market_side(m,a,"control",T)
        p=make_pick(m,a,"control",idx,deep_book(asset=a["asset_ids"][idx]),T,D(6))
        self.assertLess(p["ev"]["ev_per_dollar"],0)
        self.assertIsNone(p["ev"]["threshold"])
    def test_control_still_rejects_stale_and_wide(self):
        m=high_min_market(); a=audit_market(m,T); i=market_side(m,a,"control",T); asset=a["asset_ids"][i]
        for b in (deep_book(T-60,asset),deep_book(T,asset,bids=[{"price":".40","size":"100"}])):
            with self.assertRaises(ValueError): make_pick(m,a,"control",i,b,T,D(6))
    def test_repriced_ev_not_just_signal_gate(self):
        m=high_min_market(oneHourPriceChange=.036); a=audit_market(m,T)
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            ledgers=open_ledgers(stack,tmp,500)
            l=ledgers["experimental"]
            p=make_pick(m,a,"experimental",0,deep_book(),T,D(6))
            r,_=l.record(p,T,m,strategy=PROFILES["experimental"][0])
            b=deep_book(T+5,asks=[{"price":".51","size":"100"}])
            f=l.fill(r["id"],m,b,T+5,5)
            self.assertEqual(f["status"],"rejected")
            self.assertIn("EV below",f["reason"])
    def test_cycle_isolated_portfolios_and_dedup(self):
        m=high_min_market(acceptingOrders=True,enableOrderBook=True)
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            ledgers=open_ledgers(stack,tmp,500)
            self.assertEqual(trade_budget(ledgers["moderate"]),D(6))
            api=Mock()
            api.books.side_effect=lambda assets:{x:deep_book(T,x) for x in assets}
            api.book.side_effect=lambda x:deep_book(T+5,x)
            api.final_payout.return_value=None
            # Clock moves at simulated post-latency quote receipt.
            now=[T]
            def sleep(t): now[0]=T+5
            r=run_cycle(ledgers,api,[m],lambda _:m,clock=lambda:now[0],sleep=sleep)
            for name,l in ledgers.items():
                self.assertEqual(r["portfolios"][name]["new_fills"],1,(name,r))
                self.assertEqual(l.initial(),500)
                self.assertLessEqual(l.open_cost(),D(6))
                self.assertEqual(l.previously_filled_events(),{"event"})
            self.assertEqual(sum(v["simulated_fills"] for v in report(tmp)["portfolios"].values()),3)
    def test_old_conservative_gate_unchanged(self):
        m=market()
        with tempfile.TemporaryDirectory() as tmp, Ledger(tmp+"/old.db") as l:
            l.init_account(100)
            p=pick(ev={"decision":"TRADE_CANDIDATE","model_prob_conservative":.501})
            r,_=l.record(p,T,m)
            self.assertIn("EV below",l.fill(r["id"],m,book(T+5),T+5,5)["reason"])
