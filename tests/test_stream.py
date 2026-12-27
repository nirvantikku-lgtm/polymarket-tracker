import json
import tempfile
import unittest
from pathlib import Path

from paper import Ledger
from stream import BookCache, init_stream_db, persist_samples, evaluate_stream, choose_assets
from test_research import T, market

ASSETS={"a":{"condition_id":"c","event_id":"e"},"b":{"condition_id":"c","event_id":"e"}}

def snapshot(seq=0,asset="a",ts=T,epoch="pub",**changes):
    msg={"event_type":"book","asset_id":asset,"market":"c","seq":seq,"epoch":epoch,
         "timestamp":str(ts*1000),"bids":[{"price":".48","size":"10"}],
         "asks":[{"price":".52","size":"5"}]}
    msg.update(changes)
    return msg

def delta(seq,asset="a",ts=T+1,epoch="pub",price=".49",size="8",side="BUY",**changes):
    update=dict(asset_id=asset,seq=seq,epoch=epoch,price=price,size=size,side=side,**changes)
    return {"event_type":"price_change","market":"c","timestamp":str(ts*1000),"price_changes":[update]}

class BookTests(unittest.TestCase):
    def setUp(self): self.c=BookCache(ASSETS)
    def test_snapshot_zero_sequence_and_mirrored_independence(self):
        self.c.process([snapshot(),snapshot(asset="b")],T)
        self.c.process(delta(1,best_bid=".49",best_ask=".52"),T+1)
        self.assertEqual(self.c.books["a"].seq,1)
        self.assertEqual(self.c.books["b"].seq,0)
        self.assertEqual(len(self.c.samples(T+1)),2)
    def test_sequence_gap_discards_until_snapshot(self):
        self.c.process(snapshot(),T)
        self.assertEqual(self.c.process(delta(2),T+1),{"a"})
        self.assertEqual(self.c.samples(T+1),[])
        self.assertEqual(self.c.process(delta(3),T+1),{"a"})
        self.c.process(snapshot(4,ts=T+2),T+2)
        self.assertTrue(self.c.books["a"].valid)
        self.assertEqual(self.c.books["a"].segment,2)
    def test_duplicate_old_sequence_ignored(self):
        self.c.process(snapshot(2),T)
        self.c.process(delta(2,price=".50"),T+1)
        self.assertEqual(self.c.books["a"].seq,2)
        self.assertEqual(self.c.stats["duplicate_or_old_delta"],1)
        self.assertTrue(self.c.books["a"].valid)
    def test_epoch_restart_invalidates(self):
        self.c.process(snapshot(),T)
        self.assertEqual(self.c.process(delta(1,epoch="new"),T+1),{"a"})
        self.assertFalse(self.c.books["a"].valid)
    def test_remove_level_and_best_price_check(self):
        self.c.process(snapshot(),T)
        self.c.process(delta(1,price=".48",size="0",best_bid="0",best_ask=".52"),T+1)
        self.assertEqual(self.c.samples(T+1),[])
        self.assertTrue(self.c.books["a"].valid)
    def test_bad_best_invalidates(self):
        self.c.process(snapshot(),T)
        self.assertEqual(self.c.process(delta(1,best_bid=".50"),T+1),{"a"})
        self.assertFalse(self.c.books["a"].valid)
    def test_missing_number_fails_closed(self):
        self.c.process(snapshot(seq=None),T)
        self.assertFalse(self.c.books["a"].valid)
        self.c.process(snapshot(),T)
        self.c.process(delta(None),T+1)
        self.assertFalse(self.c.books["a"].valid)
    def test_stale_or_future_source_not_sampled(self):
        self.c.process(snapshot(),T)
        self.assertEqual(self.c.samples(T+11),[])
        self.c.process(snapshot(1,ts=T+100),T+1)
        self.assertFalse(self.c.books["a"].valid)
    def test_wrong_market_and_duplicate_levels(self):
        self.c.process(snapshot(market="wrong"),T)
        self.assertFalse(self.c.books["a"].valid)
        self.c.process(snapshot(bids=[{"price":".48","size":"10"},{"price":".48","size":"4"}]),T)
        self.assertFalse(self.c.books["a"].valid)
    def test_disconnect_and_market_resolved(self):
        self.c.process(snapshot(),T)
        self.c.disconnect(); self.assertEqual(self.c.samples(T),[])
        self.c.process(snapshot(1),T)
        self.c.process({"event_type":"market_resolved","market":"c"},T)
        self.c.process(snapshot(2),T)
        self.assertEqual(self.c.samples(T),[])
    def test_event_dedup(self):
        m=market()
        other=market(slug="two",conditionId="c2",clobTokenIds='["x","y"]')
        self.assertEqual(len(choose_assets([m,other],10,T)),1)

class StreamReportTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.l=Ledger(Path(self.tmp.name)/"stream.sqlite3")
        init_stream_db(self.l)
        self.run=self.l.db.execute("INSERT INTO stream_runs(started_at,status,requested_assets) VALUES(?,?,?)",(T,"captured",2)).lastrowid
        self.c=BookCache(ASSETS)
        self.c.process([snapshot(),snapshot(asset="b")],T)
    def tearDown(self):
        self.l.db.close(); self.tmp.cleanup()

    def test_pair_after_actual_horizon_and_distinct_event(self):
        self.assertEqual(persist_samples(self.l,self.run,self.c.samples(T)),2)
        self.assertEqual(persist_samples(self.l,self.run,self.c.samples(T)),0)
        self.c.process([delta(1,ts=T+15),delta(1,asset="b",ts=T+15)],T+15)
        persist_samples(self.l,self.run,self.c.samples(T+15))
        report=evaluate_stream(self.l,self.run)
        h=report["horizons"]["15s"]
        self.assertEqual(h["pairs_descriptive"],2)
        self.assertEqual(h["distinct_event_pairs"],1)
        self.assertEqual(h["status"],"insufficient_distinct_events")
        self.assertEqual(report["horizons"]["1m"]["distinct_event_pairs"],0)

    def test_no_pair_across_resync(self):
        persist_samples(self.l,self.run,self.c.samples(T))
        self.c.process(delta(3,ts=T+10),T+10)
        self.c.process(snapshot(4,ts=T+15),T+15)
        persist_samples(self.l,self.run,self.c.samples(T+15))
        self.assertEqual(evaluate_stream(self.l,self.run)["horizons"]["15s"]["distinct_event_pairs"],0)

    def test_no_forwardfill_older_source(self):
        persist_samples(self.l,self.run,self.c.samples(T))
        self.c.process(delta(1,ts=T+14),T+14)
        persist_samples(self.l,self.run,self.c.samples(T+15))
        self.assertEqual(evaluate_stream(self.l,self.run)["horizons"]["15s"]["distinct_event_pairs"],0)

if __name__=="__main__": unittest.main()
