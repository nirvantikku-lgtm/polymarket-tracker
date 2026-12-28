"""Isolated public NBA history. Repeated quotes never count as new forecasts."""
import argparse
import json
import sqlite3
import time
from collections import Counter
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from nba_scan import discover
from main import fetch
from research import PublicData, audit_market, epoch, validate_book
from odds import consensus, read_quotes
from forward15 import score, settle

SCHEMA = """
CREATE TABLE IF NOT EXISTS history(
 event TEXT, condition TEXT, asset TEXT, outcome TEXT, rules TEXT, start REAL,
 source REAL, received REAL, metadata REAL, bid TEXT, ask TEXT, flags TEXT,
 PRIMARY KEY(condition,asset,source));
CREATE TABLE IF NOT EXISTS predictions(
 event TEXT PRIMARY KEY, condition TEXT, asset TEXT, outcome TEXT, rules TEXT,
 start REAL, frozen REAL, mid REAL, external REAL, momentum REAL, reversal REAL,
 evidence TEXT, payout REAL, verified REAL);
CREATE TABLE IF NOT EXISTS scans(at REAL, summary TEXT);
"""


def record(db,m,book,now,odds,counts):
    a=audit_market(m,now)
    start=epoch(m.get("gameStartTime"))
    if not a["pass"] or not start or start<=now:
        counts["invalid_market"]+=1
        return
    asset=a["asset_ids"][0]
    identity=(a["event_id"],a["condition_id"],asset,a["outcomes"][0],a["rules_hash"],start)
    if not book:
        counts["missing_book"]+=1
        return
    ts=epoch(book.get("timestamp"))
    if not ts or ts>now:
        counts["invalid_source_time"]+=1
        return
    # Age is relaxed only for history. Validate identity, quantities and both sides.
    bids,asks=validate_book(book,asset,a["condition_id"],now,max_age=float("inf"))
    bid,ask=bids[0][0],asks[0][0]
    mid=float((bid+ask)/2)
    updated=epoch(m["updatedAt"])
    flags=[]
    if now-ts>30: flags.append("stale_book")
    if ask-bid>Decimal(".03"): flags.append("wide_spread")
    if now-updated>180: flags.append("old_metadata")
    if not .1<=mid<=.9: flags.append("extreme_mid")
    if start-now<=300: flags.append("near_start")
    counts.update(flags)
    cur=db.execute("INSERT OR IGNORE INTO history VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                   (*identity,ts,now,updated,str(bid),str(ask),json.dumps(flags)))
    if not cur.rowcount:
        counts["repeat"]+=1
        return
    counts["saved"]+=1
    if flags:
        counts["flagged_history_only"]+=1
        return
    counts["clean"]+=1
    if not odds:
        return
    result=consensus(a,odds,now)
    if result["status"]!="forecast":
        counts["unmatched_odds"]+=1
        return
    names=[q["bookmaker"].casefold() for q in result["quotes"]]
    if len(names)!=len(set(names)):
        counts["duplicate_source"]+=1
        return
    try:
        change=float(m.get("oneHourPriceChange"))
    except (ValueError,TypeError):
        change=None
    momentum=reversal=None
    if change is not None and .02<abs(change)<=.15:
        shift=(abs(change)*.5-.01)*(1 if change>0 else -1)
        momentum,reversal=mid+shift,mid-shift
    evidence=json.dumps(dict(source=ts,consensus=result))
    cur=db.execute("INSERT OR IGNORE INTO predictions VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)",
                   (*identity,now,mid,result["probability"],momentum,reversal,evidence))
    counts["new_pairs"]+=cur.rowcount


def collect(db,api,markets,odds=(),clock=time.time):
    counts=Counter(evaluated=len(markets),saved=0,clean=0,new_pairs=0)
    for i in range(0,len(markets),50):
        batch=markets[i:i+50]
        items=[]
        for m in batch:
            a=audit_market(m,clock())
            if a["pass"]:
                items.append((m,a["asset_ids"][0]))
            else:
                counts["invalid_market"]+=1
        if not items:
            continue
        try:
            books=api.books(list(dict.fromkeys(asset for _,asset in items)))
        except (OSError,ValueError,TypeError,AttributeError) as exc:
            counts["fetch_"+type(exc).__name__]+=len(items)
            continue
        now=clock()
        with db:
            for m,asset in items:
                try:
                    record(db,m,books.get(asset),now,odds,counts)
                except (ValueError,TypeError,KeyError,AttributeError,ArithmeticError):
                    counts["invalid_book_or_data"]+=1
    return dict(counts)


def report(db):
    n,events=db.execute("SELECT count(*),count(DISTINCT event) FROM history").fetchone()
    rows=list(db.execute("SELECT * FROM predictions WHERE payout IN (0,1)"))
    matched=[r for r in rows if r["momentum"] is not None]
    return dict(mode="OBSERVATION_ONLY",snapshots=n,events=events,
                frozen_pairs=db.execute("SELECT count(*) FROM predictions").fetchone()[0],
                sportsbook_vs_mid=score(rows,"external"),
                matched={k:score(matched,k) for k in ("external","momentum","reversal")})


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("action",choices=["run","report","settle"])
    p.add_argument("--folder",default="~/TrackerResearch")
    p.add_argument("--cycles",type=int,default=1,help="0 for continuous")
    p.add_argument("--interval",type=int,default=120)
    p.add_argument("--odds-file",help="Optional verified v0.7 CSV, refreshed externally")
    args=p.parse_args()
    if args.interval<60 or args.cycles<0:
        p.error("Minimum interval 60 seconds, cycles must be nonnegative")
    path=Path(args.folder).expanduser().resolve()/"nba-observations-v1.sqlite3"
    if args.action=="run":
        path.parent.mkdir(exist_ok=True,parents=True)
    mode={"run":"rwc","report":"ro","settle":"rw"}[args.action]
    api=PublicData(fetch)
    with closing(sqlite3.connect(path.as_uri()+"?mode="+mode,uri=True)) as db:
        db.row_factory=sqlite3.Row
        if args.action=="report":
            print(json.dumps(report(db),indent=2))
            return
        if args.action=="settle":
            print(json.dumps(settle(db,api)))
            return
        db.executescript(SCHEMA)
        cycle=0
        while not args.cycles or cycle<args.cycles:
            cycle+=1
            print("Starting observation cycle",cycle,flush=True)
            tick=time.monotonic()
            result=dict(cycle=cycle,mode="OBSERVATION_ONLY")
            try:
                markets,stats=discover(fetch,time.time())
                result["discovery"]=stats
                odds=read_quotes(args.odds_file) if args.odds_file else []
                result["observations"]=collect(db,api,markets,odds)
                if cycle%30==1:
                    result["settlement"]=settle(db,api)
            except (OSError,ValueError,TypeError,KeyError,AttributeError) as exc:
                result["error"]=type(exc).__name__
            with db:
                db.execute("INSERT INTO scans VALUES(?,?)",(time.time(),json.dumps(result)))
            print(json.dumps(result),flush=True)
            if args.cycles and cycle>=args.cycles:
                break
            time.sleep(max(5,args.interval-(time.monotonic()-tick)))


if __name__=="__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("Stopped observation collection.")
