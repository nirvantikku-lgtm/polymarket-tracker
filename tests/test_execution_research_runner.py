import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from execution_research import ExecutionResearchStore, STRATEGIES
from execution_research_runner import aggregate_api_errors, run_cycles, scan_cycle
from test_research import T, book, market


class Clock:
    def __init__(self, start=T+10): self.value=float(start)
    def now(self): return self.value
    def sleep(self, seconds): self.value += seconds


def active_market():
    m=market(slug="market-one",conditionId="c1",clobTokenIds='["a","b"]',
             outcomes='["Team A","Team B"]',events=[{"id":"event-1"}],
             updatedAt=T,oneHourPriceChange=.10,feesEnabled=False,orderMinSize="1")
    m["gameStartTime"]=T+7200
    return m


def books(ts, ask_a="0.50", ask_b="0.40", size="100"):
    return {
        "a":book(ts,market="c1",asset_id="a",min_order_size="1",
                 asks=[{"price":ask_a,"size":size}],bids=[{"price":"0.49","size":size}]),
        "b":book(ts,market="c1",asset_id="b",min_order_size="1",
                 asks=[{"price":ask_b,"size":size}],bids=[{"price":"0.39","size":size}]),
    }


class RunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.store=ExecutionResearchStore(Path(self.tmp.name)/"isolated.sqlite3")
    def tearDown(self): self.store.close(); self.tmp.cleanup()

    def test_one_cycle_records_same_event_time_for_all_strategies_without_fills(self):
        clock=Clock(); api=type("API",(),{})(); calls=[0]
        def fetch_books(assets):
            calls[0]+=1
            ts=clock.now()-1 if calls[0]==1 else clock.now()
            return {a:books(ts)[a] for a in assets}
        api.books=fetch_books
        m=active_market()
        run=self.store.create_run({},started_at=T+10)
        result=scan_cycle([m],api,self.store,run,{n.lower():_virtual_ledger() for n in STRATEGIES},
                          refresh_market=lambda slug:m,clock=clock.now,sleep=clock.sleep)
        rows=list(self.store.db.execute("SELECT event_id,strategy,event_timestamp,decision FROM shadow_comparisons ORDER BY strategy"))
        self.assertEqual(len(rows),3)
        self.assertEqual({r["event_id"] for r in rows},{"event-1"})
        self.assertEqual(len({r["event_timestamp"] for r in rows}),1)
        self.assertEqual({r["strategy"] for r in rows},set(STRATEGIES))
        self.assertEqual(result["mode"],"PAPER_SHADOW_NO_FILLS")
        self.assertTrue(all(r["decision"] in ("ALLOW","REJECT") for r in rows))
        self.assertEqual(result["candidate_decisions"],3)
        self.assertNotIn("_proposal() missing",str(result["rejection_reasons"]))
        self.assertGreater(result["decision_counts"].get("ALLOW",0),0)

    def test_repeated_market_events_are_deduplicated_with_reject_record(self):
        clock=Clock(); api=type("API",(),{})()
        api.books=lambda assets:{a:books(clock.now()-1)[a] for a in assets}
        m=active_market(); run=self.store.create_run({},started_at=T+10)
        result=scan_cycle([m,m],api,self.store,run,{n.lower():_virtual_ledger() for n in STRATEGIES},
                          refresh_market=lambda slug:m,clock=clock.now,sleep=clock.sleep)
        self.assertEqual(result["markets_selected"],1)
        self.assertEqual(result["rejection_reasons"].get("duplicate_underlying_event"),3)
        # Includes the selected event's three strategy records and three explicit duplicate rejects.
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM shadow_comparisons").fetchone()[0],6)

    def test_no_lookahead_future_market_timestamp_is_rejected(self):
        clock=Clock(); api=type("API",(),{})()
        api.books=lambda assets:{a:books(clock.now()+30)[a] for a in assets}
        m=active_market(); run=self.store.create_run({},started_at=T+10)
        result=scan_cycle([m],api,self.store,run,{n.lower():_virtual_ledger() for n in STRATEGIES},
                          refresh_market=lambda slug:m,clock=clock.now,sleep=clock.sleep)
        rows=list(self.store.db.execute("SELECT decision,rejection_reason FROM shadow_comparisons"))
        self.assertEqual(len(rows),3)
        self.assertTrue(all(r["decision"]=="REJECT" for r in rows))
        self.assertTrue(all("future" in r["rejection_reason"] for r in rows))

    def test_final_api_error_aggregation_handles_multiple_cycles(self):
        self.assertEqual(aggregate_api_errors([
            {"api_errors":{"rate_limited":2,"network":1}},
            {"api_errors":{"rate_limited":3,"other":4}},
            {"error":"cycle failed"},
        ]), {"rate_limited":5,"network":1,"other":4})

    def test_run_cycles_final_summary_aggregates_api_errors(self):
        clock=Clock(); api=type("API",(),{})()
        api.books=lambda assets: (_ for _ in ()).throw(RuntimeError("HTTP 429 rate limit"))
        result=run_cycles(market_fetcher=lambda limit:[active_market()],api=api,store=self.store,cycles=10,
                          interval_seconds=60,market_limit=1,refresh_market=lambda slug:active_market(),
                          clock=clock.now,sleep=clock.sleep)
        self.assertEqual(result["cycles"],10)
        self.assertIn("rate_limited",result["api_errors"])

    def test_cycle_runner_requires_finite_ten_cycles_and_60_second_interval(self):
        with self.assertRaises(ValueError):
            run_cycles(market_fetcher=lambda n:[],api=None,store=self.store,cycles=1)

    def test_api_rate_limit_and_retry_failures_are_counted_without_secrets(self):
        clock=Clock(); api=type("API",(),{})()
        api.books=lambda assets: (_ for _ in ()).throw(RuntimeError("HTTP 429 rate limit"))
        m=active_market(); run=self.store.create_run({},started_at=T+10)
        result=scan_cycle([m],api,self.store,run,{n.lower():_virtual_ledger() for n in STRATEGIES},
                          refresh_market=lambda slug:m,clock=clock.now,sleep=clock.sleep)
        self.assertTrue(result["api_errors"])
        self.assertIn("rate_limited",result["api_errors"])
        text=str(result)
        self.assertNotIn("api_key",text.lower())


def _virtual_ledger():
    from paper import Ledger
    ledger=Ledger(":memory:")
    ledger.init_account(500)
    return ledger


if __name__=="__main__": unittest.main()
