"""Parallel virtual portfolios with shared public quotes; no order submission."""
import argparse
import json
import math
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from decimal import Decimal as D, ROUND_DOWN
from hashlib import sha256
from pathlib import Path
from execution.metadata import execution_market
from execution.quotes import execution_quote
from paper import Ledger
from lab_profiles import PROFILES
from research import (PublicData,audit_market,book_features,decimal,epoch,fee_assumption,
                      grid_price,simulate_buy,validate_book)

def market_side(m,a,name,now):
    """Control side fixed by event identity, independent of prices/outcomes."""
    if name=="control":
        return int(sha256(a["event_id"].encode()).hexdigest(),16)%2
    age=epoch(m.get("updatedAt"))
    if age is None or not 0<=now-age<=180: raise ValueError("momentum metadata older than 3 minutes")
    ch=decimal(m.get("oneHourPriceChange"))
    if not D(".005")<=abs(ch)<=D(".15"): raise ValueError("momentum outside fixed 0.5–15 point range")
    return 0 if ch>0 else 1

def make_pick(m,a,name,idx,book,now,budget):
    if market_side(m,a,name,now)!=idx: raise ValueError("signal side changed")
    bids,asks=validate_book(book,a["asset_ids"][idx],a["condition_id"],now)
    f=book_features(bids,asks); mid=decimal(f["mid"])
    if decimal(f["spread"])>D(".03"): raise ValueError("spread above 3 points")
    if not D(".10")<=mid<=D(".85"): raise ValueError("midpoint outside 10–85 cents")
    # Same untrained momentum hypothesis for both variants. No positive edge
    # is assumed for the control, whose probability is simply the midpoint.
    p=mid if name=="control" else min(D(".99"),mid+D(".5")*abs(decimal(m["oneHourPriceChange"]))-D(".01"))
    fee,_=fee_assumption(m)
    limit=grid_price(min(mid+D(".02"),D(".97")),book.get("tick_size"),ROUND_DOWN)
    mins=[decimal(m.get("orderMinSize")),decimal(book.get("min_order_size"))]
    if min(mins)<=0: raise ValueError("minimum order constraints missing or invalid")
    hypothetical=simulate_buy(book,budget,fee,limit,*mins)
    per_share=decimal(hypothetical["total_cost"])/decimal(hypothetical["shares"])
    ev=p/per_share-1; _,floor=PROFILES[name]
    if floor is not None and ev<floor: raise ValueError("estimated executable EV below profile gate")
    return {"slug":m["slug"],"question":m.get("question"),"side_index":idx,"side":a["outcomes"][idx],
            "entry_price":float(mid),"stake":str(budget),"quote_received_at":now,
            "signal_book":book,"book_features":f,"change_1h":m.get("oneHourPriceChange"),
            "liquidity":m.get("liquidityNum") or m.get("liquidity"),"lab_profile":name,"ev":{"decision":"TRADE_CANDIDATE","model_prob_conservative":float(p),
            "ev_per_dollar":float(ev),"threshold":float(floor) if floor is not None else None,
            "model":"midpoint control; no edge hypothesis" if floor is None else "uncalibrated momentum uplift"}}

def trade_budget(ledger):
    return max(D(0),min(ledger.initial()*D(".012"),ledger.initial()*D(".02"),ledger.cash(),ledger.initial()*D(".10")-ledger.open_cost()))

def run_cycle(ledgers,api,markets,refresh,max_candidates=5,latency=5,clock=time.time,sleep=time.sleep,alternate=None):
    start=clock()
    audits=[(m,audit_market(m,start)) for m in markets]
    active=[(m,a) for m,a in audits if a["pass"]]
    chosen={}; results={}
    for name,l in ledgers.items():
        l.expire_pending(start)
        settled=l.settle(api,start)
        budget=trade_budget(l)
        res=results[name]={"settlement":settled,"market_candidates":0,"quotes_checked":0,"rejected":{},"fills":[],"new_fills":0}
        considered=[]; seen=l.previously_filled_events(); rejected=Counter()
        if budget<=0: rejected["capital limit"]=1
        else:
            for m,a in active:
                if a["event_id"] in seen: continue
                try: idx=market_side(m,a,name,start)
                except (ValueError,TypeError,KeyError,ArithmeticError) as e: rejected[str(e)]+=1; continue
                seen.add(a["event_id"]); considered.append((m,a,idx))
        # Rotate the bounded quote universe deterministically every minute, rather
        # than indefinitely polling the same failed markets. Keep first market per event.
        offset=int(start//60)*40%len(considered) if considered else 0
        chosen[name]=(considered[offset:]+considered[:offset])[:40]
        res["market_candidates"]=len(considered); res["rejected"]=rejected
    assets=list(dict.fromkeys(a["asset_ids"][i] for group in chosen.values() for m,a,i in group))
    quotes={}
    for i in range(0,len(assets),50):
        try:
            b=api.books(assets[i:i+50]); t=clock()
            quotes.update({k:(v,t) for k,v in b.items()})
        except Exception:
            # Missing batches remain explicit quote rejection counts.
            continue
    pending=[]
    for name,group in chosen.items():
        l=ledgers[name]; res=results[name]; strategy,_=PROFILES[name]
        budget=trade_budget(l)
        for m,a,idx in group:
            if sum(x[0]==name for x in pending)>=max_candidates: break
            res["quotes_checked"]+=1
            asset=a["asset_ids"][idx]
            try:
                if asset not in quotes: raise ValueError("book unavailable")
                b,at=quotes[asset]
                if clock()-at>30: raise ValueError("signal quote expired")
                p=make_pick(m,a,name,idx,b,at,budget)
                delay=float(m.get("secondsDelay") or 0)
                if not math.isfinite(delay) or not 0<=delay<=60: raise ValueError("unsupported market delay")
                row,created=l.record(p,at,m,strategy=strategy,slot_seconds=60)
                if created and row["status"]=="pending":
                    pending.append((name,l,p,row,max(latency,delay),m))
                    l.remember_book(row,b,at)
                elif created: res["rejected"][row["reason"] or row["status"]]+=1
            except (ValueError,TypeError,KeyError,ArithmeticError) as e:
                res["rejected"][str(e)]+=1
    def quote(item,trace,metadata):
        _,ledger,_,row,delay,original=item
        sleep(max(0,row["observed_at"]+delay-clock()))
        m=execution_market(original,refresh,alternate,ledger.limits.max_data_age_seconds,metadata,clock)
        b,received=execution_quote(api,row,m,delay,trace,clock,sleep)
        return m,b,received
    # Network operations are parallel; SQLite remains on the caller thread.
    with ThreadPoolExecutor(max_workers=6) as pool:
        traces=[[] for _ in pending]
        metadata_logs=[[] for _ in pending]
        futures=[pool.submit(quote,*args) for args in zip(pending,traces,metadata_logs)]
        for item,future,trace,metadata in zip(pending,futures,traces,metadata_logs):
            name,l,p,row,delay,_=item; res=results[name]
            try:
                m,b,at=future.result()
                row=l.fill(row["id"],m,b,at,delay)
            except Exception as e:
                row=l.reject(row["id"],str(e))
            res["fills"].append({"signal_id":row["id"],"quote_attempts":trace,"metadata_attempts":metadata,"question":p["question"],"side":p["side"],
                                 "status":row["status"],"reason":row["reason"],"fill":json.loads(row["fill"]) if row["fill"] else None})
            res["new_fills"]+=row["status"]=="filled"
            if row["status"]!="filled": res["rejected"][row["reason"] or row["status"]]+=1
    for name,l in ledgers.items():
        r=results[name]; r["sampling"]=l.sample(api,clock); r["cash"]=str(l.cash()); r["open_cost"]=str(l.open_cost())
        l.record_scan(start,clock(),PROFILES[name][0],"ok",r,{"mode":"PAPER_ONLY","market_count":len(markets)})
    return {"mode":"PAPER_ONLY","markets_scanned":len(markets),"audited":len(active),"portfolios":results,
            "note":"Control explicitly has no positive-EV hypothesis. Momentum probabilities are uncalibrated. Realized P&L excludes open positions; separate accounts are not a combined portfolio or matched-event strategy comparison."}

def open_ledgers(stack,directory,bankroll=None):
    root=Path(directory)
    if bankroll is not None: root.mkdir(parents=True,exist_ok=True)
    ledgers={}
    for name in PROFILES:
        path=root/f"lab-{name}.sqlite3"
        if bankroll is None and not path.is_file(): continue
        l=stack.enter_context(Ledger(path))
        if bankroll is not None: l.init_account(bankroll)
        ledgers[name]=l
    return ledgers

def report(directory):
    with ExitStack() as stack:
        ledgers=open_ledgers(stack,directory)
        keys=("initial_cash","available_cash","aggregate_open_cost","simulated_fills","settled","open","realized_net_pnl","win_rate","successful_scans","failed_scans","brier_score")
        return {"mode":"PAPER_ONLY","portfolios":{n:{k:r[k] for k in keys} for n,l in ledgers.items() for r in [l.report()]},
                "note":"Separate virtual bankrolls. Realized P&L excludes open positions. Control is not an edge claim."}

def cli(args):
    if args.action=="report":
        print(json.dumps(report(args.directory),indent=2)); return
    if not 1<=args.limit<=1000 or not 1<=args.max_candidates<=10 or not 15<=args.interval<=3600 or not 1<=args.latency<=60 or args.cycles is not None and args.cycles<1:
        raise ValueError("invalid paper lab limits")
    from main import top_markets,fetch,market_by_slug,direct_market_by_slug
    api=PublicData(fetch)
    with ExitStack() as stack:
        ledgers=open_ledgers(stack,args.directory,args.bankroll)
        cycle=0
        while args.cycles is None or cycle<args.cycles:
            tick=time.monotonic(); start=time.time(); cycle+=1
            try: r=run_cycle(ledgers,api,top_markets(args.limit),market_by_slug,args.max_candidates,args.latency,alternate=direct_market_by_slug)
            except Exception as e:
                r={"mode":"PAPER_ONLY","error":str(e)}
                for n,l in ledgers.items(): l.record_scan(start,time.time(),PROFILES[n][0],"error",r,{})
            print(json.dumps(dict(r,cycle=cycle),separators=(",",":")),flush=True)
            if args.cycles is not None and cycle>=args.cycles: break
            time.sleep(max(0,args.interval-(time.monotonic()-tick)))

if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["run","report"])
    p.add_argument("--directory",default="lab-data")
    p.add_argument("--bankroll",type=float,default=500)
    p.add_argument("--limit",type=int,default=300)
    p.add_argument("--max-candidates",type=int,default=5)
    p.add_argument("--interval",type=int,default=60)
    p.add_argument("--latency",type=int,default=5)
    p.add_argument("--cycles",type=int)
    cli(p.parse_args())
