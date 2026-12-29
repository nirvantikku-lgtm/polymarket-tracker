"""Public-data-only paired-outcome arbitrage diagnostics, not a trading account."""
import argparse
import json
import math
import sqlite3
import time
from collections import Counter
from decimal import Decimal as D, ROUND_DOWN
from pathlib import Path
from research import (PublicData,audit_market,canonical,decimal,epoch,fee_amount,
                      fee_assumption,fingerprint,validate_book)

QTY=D("25")
RESERVE=D(".10")  # Explicit assumed settlement/operational cost; not verified gas.
MIN_ROI=D(".01")
SCHEMA="""
CREATE TABLE IF NOT EXISTS arb_scans (
 id INTEGER PRIMARY KEY, started REAL NOT NULL, completed REAL NOT NULL, summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS arb_quotes (
 id INTEGER PRIMARY KEY, condition_id TEXT NOT NULL, at REAL NOT NULL, source_key TEXT UNIQUE NOT NULL,
 status TEXT NOT NULL, net TEXT, data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS arb_cond_time ON arb_quotes(condition_id,at);
CREATE TABLE IF NOT EXISTS arb_trials (
 quote_id INTEGER PRIMARY KEY REFERENCES arb_quotes(id), status TEXT NOT NULL, data TEXT NOT NULL
);
"""

class Journal:
    def __init__(self,path):
        self.db=sqlite3.connect(path,timeout=10)
        self.db.row_factory=sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
    def __enter__(self): return self
    def __exit__(self,*args): self.db.close()
    def observe(self,a,at,key,status,net,data):
        with self.db:
            c=self.db.execute("INSERT OR IGNORE INTO arb_quotes(condition_id,at,source_key,status,net,data) VALUES(?,?,?,?,?,?)",
                              (a["condition_id"],at,key,status,str(net) if net is not None else None,canonical(data)))
        return c.lastrowid if c.rowcount else None
    def trial(self,id,status,data):
        # Commit before proceeding to the next leg; interruption is visible.
        with self.db:
            self.db.execute("INSERT INTO arb_trials VALUES(?,?,?) ON CONFLICT(quote_id) DO UPDATE SET status=excluded.status,data=excluded.data",
                            (id,status,canonical(data)))
    def scan(self,start,end,summary):
        with self.db:
            self.db.execute("INSERT INTO arb_scans(started,completed,summary) VALUES(?,?,?)",(start,end,canonical(summary)))

def exact_fill(levels,qty,fee,cap,buy=True):
    """All-or-none hypothetical fill at displayed executable prices."""
    remain=decimal(qty); qty=remain
    if qty<=0 or qty!=qty.quantize(D(".01"),rounding=ROUND_DOWN): raise ValueError("invalid share size")
    gross=fees=D(0); used=[]
    for price,available in levels:
        if buy and price>cap: break
        if not buy and price<cap: break
        take=min(remain,available).quantize(D(".01"),rounding=ROUND_DOWN)
        if take<=0: continue
        charge=fee_amount(price,take,fee)
        gross+=price*take; fees+=charge; remain-=take
        used.append([str(price),str(take),str(charge)])
        if remain==0: break
    if remain!=0: raise ValueError("insufficient full displayed depth within cap")
    return {"shares":str(qty),"notional":str(gross),"fee":str(fees),
            "cash":str(gross+fees if buy else gross-fees),"worst_price":used[-1][0],"levels":used}

def check_pair(a,books,at,not_before=None):
    result=[]; ts=[]
    for asset in a["asset_ids"]:
        raw=books.get(asset)
        if raw is None: raise ValueError("missing paired book")
        bids,asks=validate_book(raw,asset,a["condition_id"],at,max_age=5)
        stamp=epoch(raw["timestamp"])
        if stamp>at: raise ValueError("future source quote")
        if not_before is not None and stamp<not_before: raise ValueError("source quote predates modeled latency")
        ts.append(stamp)
        # Bound stored depth and deliberately never use deeper levels.
        if len(bids)>20: bids=bids[:20]
        if len(asks)>20: asks=asks[:20]
        result.append({"asset":asset,"timestamp":stamp,"received_at":at,
                       "min_shares":decimal(raw.get("min_order_size")),
                       "bids":bids,"asks":asks})
    if abs(ts[0]-ts[1])>2: raise ValueError("paired book timestamp skew exceeds 2s")
    return result

def minimums(m,b,f):
    if decimal(m.get("orderMinSize"))<=0 or b["min_shares"]<=0: raise ValueError("invalid minimum constraints")
    if decimal(f["notional"])<decimal(m["orderMinSize"]) or decimal(f["shares"])<b["min_shares"]:
        raise ValueError("below documented order minimum")

def pair_value(m,pair,caps=None):
    fee,_=fee_assumption(m)
    if caps is None: caps=(D(".99"),D(".99"))
    fills=[exact_fill(b["asks"],QTY,fee,cap) for b,cap in zip(pair,caps)]
    for b,f in zip(pair,fills): minimums(m,b,f)
    cost=sum((decimal(f["cash"]) for f in fills),D(0))
    net=QTY-cost-RESERVE
    return {"fills":fills,"cost":str(cost),"projected_net":str(net),"net_roi":str(net/cost),
            "passes":net>=MIN_ROI*cost,"caps":[f["worst_price"] for f in fills],
            "gross_best_ask_edge":str(1-sum((b["asks"][0][0] for b in pair),D(0)))}

def compact(pair):
    return [{"asset":b["asset"],"timestamp":b["timestamp"],"received_at":b["received_at"],
             "min_shares":str(b["min_shares"]),
             "bids":[[str(p),str(q)] for p,q in b["bids"]],
             "asks":[[str(p),str(q)] for p,q in b["asks"]]} for b in pair]

def same_market(original,a,m,at,delay):
    if not m: raise ValueError("market missing at recheck")
    b=audit_market(m,at)
    if not b["pass"] or any(b[k]!=a[k] for k in ("condition_id","event_id","asset_ids","outcomes","rules_hash")):
        raise ValueError("market identity or rules changed")
    if fee_assumption(original)[0]!=fee_assumption(m)[0]: raise ValueError("fee schedule changed")
    if market_delay(m)>delay: raise ValueError("market delay increased")
    return m

def market_delay(m):
    d=float(m.get("secondsDelay") or 0)
    if not math.isfinite(d) or not 0<=d<=60: raise ValueError("unsupported market delay")
    return d

def later_pair(api,a,target,clock,sleep,tries=3):
    # Retry a stale/unavailable response only within a bounded window. Never
    # change caps or reinterpret an older quote as executable.
    sleep(max(0,target-clock()))
    last=None
    for attempt in range(tries):
        try:
            raw=api.books(a["asset_ids"]); at=clock()
            if at>target+15: raise ValueError("delayed quote exceeded 15s window")
            return check_pair(a,raw,at,target)
        except (ValueError,KeyError,TypeError,ArithmeticError,OSError) as e:
            last=e
        if attempt+1<tries and clock()<target+15: sleep(1)
        else: break
    raise ValueError(str(last or "no later paired quote"))

def trial(j,id,m,a,signal,pair,api,refresh,latency=5,clock=time.time,sleep=time.sleep):
    at=pair[0]["received_at"]; delay=max(latency,market_delay(m))
    caps=[decimal(p) for p in signal["caps"]]
    data={"slug":m["slug"],"signal":signal,"signal_at":at,"latency":delay,
          "shares":str(QTY),"reserve_assumption":str(RESERVE),"mode":"INDEPENDENT_DIAGNOSTIC"}
    j.trial(id,"awaiting_first_leg",data)
    try:
        refreshed=refresh(m["slug"])
        same_market(m,a,refreshed,clock(),delay)
        first=later_pair(api,a,at+delay,clock,sleep)
        same_market(m,a,refreshed,first[0]["received_at"],delay)
        data["first_recheck_books"]=compact(first)
        check=pair_value(refreshed,first,caps)
        if not check["passes"]: raise ValueError("opportunity decayed before first leg")
        first_fill=check["fills"][0]
        data.update(first_book=compact(first),first_fill=first_fill,first_at=first[0]["received_at"])
        j.trial(id,"first_leg_only",data)
    except Exception as e:
        data["reason"]=str(e)
        j.trial(id,"no_first_fill",data)
        return "no_first_fill"
    try:
        refreshed=refresh(m["slug"])
        same_market(m,a,refreshed,clock(),delay)
        second=later_pair(api,a,data["first_at"]+delay,clock,sleep)
        same_market(m,a,refreshed,second[0]["received_at"],delay)
        fee,_=fee_assumption(refreshed)
        data["second_recheck_books"]=compact(second)
        f=exact_fill(second[1]["asks"],QTY,fee,caps[1])
        minimums(refreshed,second[1],f)
        cost=decimal(first_fill["cash"])+decimal(f["cash"])
        net=QTY-cost-RESERVE
        if net<MIN_ROI*cost: raise ValueError("second leg repriced below fixed net threshold")
        data.update(second_book=compact(second),second_fill=f,second_at=second[1]["received_at"],
                    projected_pair_net=str(net),total_pair_cost=str(cost))
        j.trial(id,"paired_unsettled",data)
        return "paired_unsettled"
    except Exception as e:
        data["second_leg_reason"]=str(e)
        data["second_failure_at"]=clock()
        j.trial(id,"unwind_pending",data)
    try:
        target=data["second_failure_at"]+delay
        refreshed=refresh(m["slug"])
        same_market(m,a,refreshed,clock(),delay)
        # Unwind uses a genuinely later bid for the first asset only. The other
        # asset need not be healthy merely to price residual exit risk.
        sleep(max(0,target-clock()))
        raw=api.book(a["asset_ids"][0]); now=clock()
        bids,asks=validate_book(raw,a["asset_ids"][0],a["condition_id"],now,5)
        stamp=epoch(raw["timestamp"])
        if not target<=stamp<=now or now>target+15: raise ValueError("unwind quote stale or late")
        same_market(m,a,refreshed,now,delay)
        fee,_=fee_assumption(refreshed)
        f=exact_fill(bids[:20],QTY,fee,D(".01"),buy=False)
        # Apply documented minimums to exit as well; low-value residual may be unpriceable.
        minimums(refreshed,{"min_shares":decimal(raw.get("min_order_size"))},f)
        data.update(unwind_fill=f,unwind_at=now,unwind_source_at=stamp,
                    simulated_unwind_pnl=str(decimal(f["cash"])-decimal(first_fill["cash"])-RESERVE))
        j.trial(id,"unwound",data)
        return "unwound"
    except Exception as e:
        data["unwind_reason"]=str(e)
        data["unpriced_cost"]=first_fill["cash"]
        j.trial(id,"residual_unpriced",data)
        return "residual_unpriced"

def scan(j,api,markets,refresh,conditions=24,max_trials=1,latency=5,clock=time.time,sleep=time.sleep):
    start=clock(); audited=[]; seen=set(); counts=Counter()
    for m in markets:
        a=audit_market(m,start)
        if not a["pass"] or a["condition_id"] in seen: continue
        try: fee_assumption(m); market_delay(m)
        except (ValueError,TypeError,ArithmeticError): counts["unknown fee or delay"]+=1; continue
        seen.add(a["condition_id"]); audited.append((m,a))
    off=int(start//60)*conditions%len(audited) if audited else 0
    selected=(audited[off:]+audited[:off])[:conditions]
    raw={}; retrieved=clock()
    if selected:
        raw=api.books([asset for _,a in selected for asset in a["asset_ids"]]); retrieved=clock()
    candidates=[]; opportunities=0; unique=0
    for m,a in selected:
        try:
            pair=check_pair(a,raw,retrieved)
            # The same source snapshot observed repeatedly is not fresh evidence.
            key=fingerprint({"condition":a["condition_id"],"books":[{k:v for k,v in b.items() if k!="received_at"} for b in compact(pair)]})
            try:
                value=pair_value(m,pair)
            except (ValueError,TypeError,KeyError,ArithmeticError) as e:
                id=j.observe(a,retrieved,key,"not_fillable",None,{"slug":m["slug"],"reason":str(e),"book_timestamps":[b["timestamp"] for b in pair]})
                unique+=id is not None
                counts[str(e)]+=1
                continue
            status="opportunity" if value["passes"] else "below_net_threshold"
            id=j.observe(a,retrieved,key,status,value["projected_net"],{"slug":m["slug"],"value":value,
                         "book_timestamps":[b["timestamp"] for b in pair],
                         **({"signal_books":compact(pair),"fee_model":fee_assumption(m)[0],"rules_hash":a["rules_hash"]} if value["passes"] else {})})
            if id is None: counts["duplicate source pair"]+=1; continue
            unique+=1
            if value["passes"]:
                opportunities+=1; candidates.append((id,m,a,value,pair))
            else: counts[status]+=1
        except (ValueError,TypeError,KeyError,ArithmeticError) as e: counts[str(e)]+=1
    outcomes=Counter()
    # Fixed scan order; do not pick whichever trial later performed best.
    for id,m,a,value,pair in candidates[:max_trials]:
        outcomes[trial(j,id,m,a,value,pair,api,refresh,latency,clock,sleep)]+=1
    r={"mode":"PAPER_ARBITRAGE_DIAGNOSTIC","scanned":len(markets),"audited_fee_known":len(audited),
       "pair_requests":len(selected),"unique_pair_observations":unique,"opportunities":opportunities,
       "attempted_trials":sum(outcomes.values()),"trial_outcomes":dict(outcomes),"blockers":dict(counts)}
    j.scan(start,clock(),r)
    return r

def report(j):
    counts=dict(j.db.execute("SELECT status,count(*) FROM arb_quotes GROUP BY status").fetchall())
    trials=[dict(x) for x in j.db.execute("SELECT * FROM arb_trials ORDER BY quote_id")]
    statuses=Counter(x["status"] for x in trials)
    paired=unwind=unpriced=D(0)
    for x in trials:
        d=json.loads(x["data"])
        if x["status"]=="paired_unsettled": paired+=decimal(d["projected_pair_net"])
        if x["status"]=="unwound": unwind+=decimal(d["simulated_unwind_pnl"])
        if x["status"] in ("first_leg_only","unwind_pending","residual_unpriced"):
            unpriced+=decimal(d["first_fill"]["cash"])
    # Observed runs of opportunities, not continuously proven tradable windows.
    durations=[]
    for c in j.db.execute("SELECT DISTINCT condition_id FROM arb_quotes"):
        prev=None; begin=None
        for r in j.db.execute("SELECT at,status FROM arb_quotes WHERE condition_id=? ORDER BY at",(c[0],)):
            if r["status"]!="opportunity" or prev is not None and r["at"]-prev>90:
                if begin is not None: durations.append(prev-begin)
                begin=prev=None
            if r["status"]=="opportunity":
                if begin is None: begin=r["at"]
                prev=r["at"]
        if begin is not None: durations.append(prev-begin)
    return {"mode":"PAPER_ARBITRAGE_DIAGNOSTIC","scan_count":j.db.execute("SELECT count(*) FROM arb_scans").fetchone()[0],
            "paired_observations":counts,"trial_outcomes":dict(statuses),
            "projected_unsettled_pair_net":str(paired),"simulated_unwind_pnl":str(unwind),
            "unpriced_first_leg_cost":str(unpriced),"observed_opportunity_runs":len(durations),
            "max_observed_run_span_seconds":max(durations,default=None),
            "note":"Independent hypothetical trials, not a funded portfolio or realized arb profits. Pair payouts are projected, not observed redemption. The time between sampled quotes is unobserved; no assumption of continuous availability."}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["run","report"])
    p.add_argument("--db",default="arb-lab.sqlite3"); p.add_argument("--limit",type=int,default=300)
    p.add_argument("--conditions",type=int,default=24); p.add_argument("--trials",type=int,default=1)
    p.add_argument("--latency",type=int,default=5); p.add_argument("--interval",type=int,default=60); p.add_argument("--cycles",type=int)
    a=p.parse_args()
    if not 1<=a.limit<=1000 or not 1<=a.conditions<=25 or not 0<=a.trials<=3 or not 1<=a.latency<=60 or not 15<=a.interval<=3600 or a.cycles is not None and a.cycles<=0:
        p.error("invalid scan configuration")
    if a.action=="report" and not Path(a.db).is_file(): p.error("no arb research database yet")
    with Journal(a.db) as j:
        if a.action=="report": print(json.dumps(report(j),indent=2)); return
        from main import top_markets,fetch,market_by_slug
        api=PublicData(fetch); n=0
        while a.cycles is None or n<a.cycles:
            start=time.time(); tick=time.monotonic(); n+=1
            try: r=scan(j,api,top_markets(a.limit),market_by_slug,a.conditions,a.trials,a.latency)
            except Exception as e:
                r={"mode":"PAPER_ARBITRAGE_DIAGNOSTIC","error":str(e)}
                j.scan(start,time.time(),r)
            print(json.dumps(dict(r,cycle=n),separators=(",",":")),flush=True)
            if a.cycles is not None and n>=a.cycles: break
            time.sleep(max(0,a.interval-(time.monotonic()-tick)))

if __name__=="__main__": main()
