import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

from execution_research import (ExecutionResearchStore, record_closing_proxy,
                                refresh_quote_after_latency, report_execution_quality)
from test_research import T, book


def pair(ts, ask="0.40", depth="100"):
    return {"a": book(ts, market="cond", asset_id="a", asks=[{"price":ask,"size":depth}],
                      bids=[{"price":"0.39","size":"100"}]),
            "b": book(ts, market="cond", asset_id="b", asks=[{"price":"0.50","size":depth}],
                      bids=[{"price":"0.49","size":"100"}])}


class ExecutionResearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=ExecutionResearchStore(Path(self.tmp.name)/"execution-v014.sqlite3")
        self.run=self.store.create_run({"purpose":"unit test"},started_at=T)

    def tearDown(self):
        self.store.close(); self.tmp.cleanup()

    def test_refresh_retries_stale_then_accepts_fresh_quote(self):
        now=[T+10]
        api=Mock()
        api.books.side_effect=[pair(T+4),pair(T+9)]
        result=refresh_quote_after_latency(api,["a","b"],"cond",signal_at=T,latency_seconds=5,
            now_fn=lambda:now[0],sleep_fn=lambda _:None,max_age=10,retry_delays=(1,))
        self.assertEqual(result["status"],"recovered")
        self.assertEqual(result["retry_count"],1)
        self.assertEqual(result["source_timestamp"],T+9)

    def test_future_timestamp_and_network_failures_fail_closed(self):
        now=[T+10]
        api=Mock(); api.books.side_effect=[pair(T+20),OSError("offline"),OSError("offline")]
        result=refresh_quote_after_latency(api,["a","b"],"cond",signal_at=T,latency_seconds=5,
            now_fn=lambda:now[0],sleep_fn=lambda _:None,max_age=30,retry_delays=(1,))
        self.assertEqual(result["status"],"rejected")
        self.assertIn("network failure",result["rejection_reason"])
        api.books.side_effect=[pair(T+20)]
        future=refresh_quote_after_latency(api,["a","b"],"cond",signal_at=T,latency_seconds=5,
            now_fn=lambda:now[0],sleep_fn=lambda _:None,max_age=30,retry_delays=())
        self.assertEqual(future["status"],"rejected")
        self.assertIn("future",future["rejection_reason"])

    def test_unchanged_books_are_not_reported_as_network_failure(self):
        now=[T+10]; same=pair(T+9); api=Mock(); api.books.side_effect=[same,same]
        result=refresh_quote_after_latency(api,["a","b"],"cond",signal_at=T,latency_seconds=5,
            now_fn=lambda:now[0],sleep_fn=lambda _:None,max_age=20,retry_delays=(1,),signal_books=same)
        self.assertEqual(result["status"],"rejected")
        self.assertTrue(result["unchanged_snapshot"])
        self.assertEqual(result["failure_kind"],"unchanged_snapshot")

    def test_failed_retries_record_measurements(self):
        now=[T+10]; api=Mock(); api.books.side_effect=OSError("network")
        result=refresh_quote_after_latency(api,["a","b"],"cond",signal_at=T,latency_seconds=5,
            now_fn=lambda:now[0],sleep_fn=lambda _:None,max_age=20,retry_delays=(1,2,4))
        self.assertEqual(api.books.call_count,4)
        self.assertEqual(result["retry_count"],4)
        self.assertEqual(result["failure_kind"],"network_or_data_failure")

    def test_matched_comparison_records_all_strategies_and_rejections(self):
        signals={name:{"timestamp":datetime.fromtimestamp(T,timezone.utc).isoformat(),
                       "decision":"ALLOW" if name=="Control" else "REJECT",
                       "probability":0.6,"market_baseline":0.5,"outcome":"YES",
                       "rejection_reason":None if name=="Control" else "insufficient depth"}
                 for name in ("Control","Moderate","Experimental")}
        self.store.record_comparisons(self.run,"event-1","market-1",datetime.fromtimestamp(T,timezone.utc).isoformat(),signals)
        report=report_execution_quality(self.store)
        self.assertEqual(report["decisions"],3)
        self.assertEqual(report["decision_counts"],{"ALLOW":1,"REJECT":2})
        self.assertEqual(report["rejection_reasons"],{"insufficient depth":2})
        self.assertEqual(report["matched_event_comparison"]["Control"]["identical_event_count"],1)

    def test_duplicate_event_is_not_double_counted(self):
        signals={name:{"timestamp":T,"decision":"REJECT","rejection_reason":"gate"}
                 for name in ("Control","Moderate","Experimental")}
        self.store.record_comparisons(self.run,"e1","m1",T,signals)
        with self.assertRaises(Exception):
            self.store.record_comparisons(self.run,"e1","m2",T,signals)
        count=self.store.db.execute("SELECT count(*) FROM shadow_comparisons").fetchone()[0]
        self.assertEqual(count,3)

    def test_insufficient_liquidity_is_preserved_as_rejection(self):
        api=Mock(); api.books.return_value={"a":pair(T+9)["a"],"b":book(T+9,market="cond",asset_id="b",asks=[],bids=[{"price":".49","size":"1"}])}
        result=refresh_quote_after_latency(api,["a","b"],"cond",signal_at=T,latency_seconds=5,
            now_fn=lambda:T+10,sleep_fn=lambda _:None,max_age=10,retry_delays=())
        self.assertEqual(result["status"],"rejected")
        self.assertIn("empty",result["rejection_reason"])

    def test_closing_proxy_windows_and_no_lookahead(self):
        start=T+3600
        sampled=T+3600-3600
        result=record_closing_proxy(self.store,self.run,event_id="ev",market_id="market",scheduled_start=start,
            sampled_at=sampled,outcome="YES",asset_id="a",condition_id="cond",
            book=book(sampled,market="cond",asset_id="a",bids=[{"price":".4","size":"50"}],asks=[{"price":".41","size":"50"}]),
            target_shares=10,fee_model={"kind":"flat","rate":"0.01"})
        self.assertEqual(result["status"],"recorded")
        self.assertEqual(result["window_minutes"],60)
        future=record_closing_proxy(self.store,self.run,event_id="ev2",market_id="market",scheduled_start=start,
            sampled_at=start+1,outcome="YES",asset_id="a",condition_id="cond",
            book=book(start+1,market="cond",asset_id="a",bids=[{"price":".4","size":"50"}],asks=[{"price":".41","size":"50"}]),
            target_shares=1,fee_model={"kind":"flat","rate":"0"})
        self.assertEqual(future["status"],"rejected")
        self.assertIn("outside",future["reason"])


if __name__=="__main__": unittest.main()
