"""Chronological, no-stake replay on previously recorded full order books."""
import json
from collections import defaultdict, Counter
from decimal import Decimal as D
from research import simulate_buy, liquidation, decimal
from stream import _has_stream_tables


def later_quote(rows,anchor,target,tolerance):
    """First *observed* eligible quote. No interpolation/backfill or gap bridging."""
    for b in rows:
        if b["sampled_at"]<target: continue
        if b["sampled_at"]>target+tolerance: break
        if b["publisher_epoch"]!=anchor["publisher_epoch"] or b["segment"]!=anchor["segment"]:
            # Treat a resubscription as an unobservable interval, not execution.
            return None
        if b["seq"]<=anchor["seq"] or b["received_at"]<target or b["source_at"]<target: continue
        return b
    return None


def replay_rows(rows, strategy, latency=5, horizon=15, fee_bps=100, budget=2, min_notional=1, min_shares=1):
    if strategy not in ("control","imbalance"): raise ValueError("unknown replay strategy")
    if not 1<=latency<=60 or not 5<=horizon<=3600: raise ValueError("invalid latency/horizon")
    fee_bps=decimal(fee_bps); budget=decimal(budget)
    if not 0<=fee_bps<=1000 or not 0<budget<=100: raise ValueError("invalid fee stress/budget")
    fee={"kind":"flat","rate":str(fee_bps/10000)}
    by_asset=defaultdict(list); anchors={}
    for row in sorted(rows,key=lambda r:(r["sampled_at"],r.get("id",0))):
        by_asset[row["asset_id"]].append(row)
        if row["ask"]-row["bid"]>.030000001: continue
        if strategy=="imbalance" and row["imbalance"]<.60: continue
        # First decision that meets the fixed signal rule. Its success/failure
        # never determines whether we choose a replacement anchor.
        anchors.setdefault(row["event_id"],row)
    results=[]
    for a in anchors.values():
        r={"event_id":a["event_id"],"asset_id":a["asset_id"],"signal_at":a["sampled_at"]}
        quotes=by_asset[a["asset_id"]]
        entry=later_quote(quotes,a,a["sampled_at"]+latency,10)
        if entry is None:
            results.append(dict(r,status="entry_missing")); continue
        try:
            book=json.loads(entry["raw_book"])
            price_cap=min(D(".99"),decimal(a["ask"])+D(".01"))
            f=simulate_buy(book,budget,fee,price_cap,min_notional,min_shares)
        except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
            results.append(dict(r,status="entry_rejected",reason=str(exc))); continue
        r.update(entry_at=entry["sampled_at"],fill=f)
        # Exit clock begins at the observed fill timestamp, not at signal time.
        exit_quote=later_quote(quotes,entry,entry["sampled_at"]+horizon,15)
        if exit_quote is None:
            results.append(dict(r,status="exit_missing")); continue
        try:
            proceeds=liquidation(json.loads(exit_quote["raw_book"]),f["shares"],fee)
        except (ValueError,TypeError,KeyError,ArithmeticError):
            proceeds=None
        if proceeds is None:
            results.append(dict(r,status="exit_depth_insufficient")); continue
        pnl=proceeds-decimal(f["total_cost"])
        results.append(dict(r,status="closed",exit_at=exit_quote["sampled_at"],proceeds=str(proceeds),pnl=str(pnl)))
    closed=[r for r in results if r["status"]=="closed"]
    cost=sum((decimal(r["fill"]["total_cost"]) for r in closed),D(0))
    pnl=sum((decimal(r["pnl"]) for r in closed),D(0))
    unpriced=sum((decimal(r["fill"]["total_cost"]) for r in results if r.get("fill") and r["status"]!="closed"),D(0))
    return {"strategy":strategy,"fee_bps_assumption":str(fee_bps),"anchors":len(anchors),"outcomes":dict(Counter(r["status"] for r in results)),
            "closed_round_trips":len(closed),"closed_realized_pnl":str(pnl),"closed_roi":float(pnl/cost) if cost else None,
            "unpriced_entry_cost":str(unpriced),"rows":results}


def replay_run(ledger,run_id=None,latency=5,horizon=15,budget=2,fee_bps=None):
    if not _has_stream_tables(ledger):
        return {"run_id":run_id,"status":"no_stream_data","reason":"stream tables missing",
                "mode":"RESEARCH_REPLAY_ONLY","source_samples":0,"cohorts":[]}
    if run_id is None: run_id=ledger.db.execute("SELECT max(id) FROM stream_runs WHERE status='captured'").fetchone()[0]
    if run_id is None:
        return {"run_id":None,"status":"no_stream_data","reason":"no completed captured stream run",
                "mode":"RESEARCH_REPLAY_ONLY","source_samples":0,"cohorts":[]}
    run=ledger.db.execute("SELECT * FROM stream_runs WHERE id=?",(run_id,)).fetchone()
    if not run or run["status"]!="captured": raise ValueError("replay requires a completed captured stream run")
    rows=[dict(r) for r in ledger.db.execute("SELECT * FROM stream_samples WHERE run_id=? ORDER BY sampled_at,id",(run_id,))]
    rates=[fee_bps] if fee_bps is not None else [0,100,200]
    return {"run_id":run_id,"mode":"RESEARCH_REPLAY_ONLY","source_samples":len(rows),"latency_seconds":latency,"hold_seconds":horizon,
            "per_independent_event_budget":str(budget),"min_order_assumptions":{"notional_usd":1,"shares":1},"price_cap_above_signal_ask":.01,
            "cohorts":[replay_rows(rows,s,latency,horizon,b,budget) for s in ("control","imbalance") for b in rates],
            "note":"Independent-event hypothetical round trips, not live paper-account fills or portfolio returns. As-recorded later quotes only, no gaps bridged. Displayed depth is not guaranteed execution. Flat fee and minimum-order assumptions are stress tests; older stream runs lack verified contract constraints. Control buys first qualifying quote regardless of prediction; imbalance threshold was pre-specified, not evidence of edge. Missing exits remain unpriced."}
