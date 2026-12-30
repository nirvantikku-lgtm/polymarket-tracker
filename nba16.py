"""Prospective NBA research. No provider requests, live orders, or portfolio writes."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from collections import Counter
from contextlib import closing
import http.client
import json
from pathlib import Path
import sqlite3
import time

from forward15 import score, settle
from main import fetch, market_by_slug
from nba_feed import match, compare
from nba_scan import discover, normalize_gamma_times
from research import PublicData, audit_market, decimal, epoch, fee_assumption, simulate_buy, validate_book

SCHEMA = """
CREATE TABLE IF NOT EXISTS predictions(
 event TEXT PRIMARY KEY, condition TEXT UNIQUE, asset TEXT, outcome TEXT, start REAL,
 frozen REAL, mid REAL, external REAL, reversal REAL, evidence TEXT,
 execution TEXT DEFAULT 'pending', shares TEXT, cost TEXT, fees TEXT,
 payout REAL, verified REAL);
CREATE TABLE IF NOT EXISTS trial_log(event TEXT PRIMARY KEY, latency REAL, reason TEXT);
CREATE TABLE IF NOT EXISTS runs(at REAL, summary TEXT);
"""


def reader(path):
    db=sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)
    db.row_factory=sqlite3.Row
    return db


def reversal(history,identity,now,mid):
    row=history.execute("""SELECT bid,ask FROM history WHERE event=? AND condition=?
        AND asset=? AND outcome=? AND rules=? AND start=? AND flags='[]'
        AND received BETWEEN ? AND ? AND source BETWEEN ? AND received
        ORDER BY received DESC LIMIT 1""",(*identity,now-3900,now-3600,now-3930)).fetchone()
    if not row:
        return None
    past=(float(row[0])+float(row[1]))/2
    return min(.99,max(.01,mid+.5*(past-mid)))


def book_price(book,asset,condition,now):
    bids,asks=validate_book(book,asset,condition,now)
    if epoch(book["timestamp"])>now or asks[0][0]-bids[0][0]>decimal(".03"):
        raise ValueError("book time or spread")
    return float((bids[0][0]+asks[0][0])/2),asks[0][0]


def trial(m,book,asset,cap,p,signal,now):
    delay=float(m.get("secondsDelay") or 0)
    if not 0<=delay<=60 or not signal+max(5,delay)<=epoch(book.get("timestamp"))<=now<=signal+max(5,delay)+15:
        raise ValueError("latency")
    book_price(book,asset,m["conditionId"],now)
    rate,_=fee_assumption(m)
    mins=[decimal(m.get("orderMinSize")),decimal(book.get("min_order_size"))]
    if min(mins)<=0:
        raise ValueError("minimums")
    f=simulate_buy(book,6,rate,cap,*mins)
    if decimal(p)*decimal(f["shares"])<decimal("1.02")*decimal(f["total_cost"]):
        raise ValueError("edge")
    return f




def scan(db,history,markets,games,api,clock=time.time,sleep=time.sleep,refresh=None):
    counts=Counter(enrolled=0,simulated=0)
    pending=[]
    exec_errors=(ValueError,KeyError,TypeError,ArithmeticError,OSError,AttributeError,http.client.HTTPException)
    def execute(m,a_orig,asset,cap,p,signal):
        values=(None,None,None)
        now=None
        reason=None
        try:
            delay=float(m.get("secondsDelay") or 0)
            if not 0<=delay<=60:
                raise ValueError("delay")
            sleep(max(0,signal+max(5,delay)-clock()))
            refreshed=m
            if refresh is not None:
                slug=m.get("slug")
                if not slug:
                    raise ValueError("missing_slug")
                refreshed=refresh(slug)
                if not refreshed:
                    raise ValueError("market_missing")
            book=api.book(asset)
            now=clock()
            if refresh is not None:
                refreshed=normalize_gamma_times(refreshed)
                a_now=audit_market(refreshed,now)
                if (not a_now["pass"]
                        or any(a_now[k]!=a_orig[k] for k in ("condition_id","event_id","asset_ids","outcomes","rules_hash"))):
                    raise ValueError("market_changed")
                new_delay=float(refreshed.get("secondsDelay") or 0)
                if not 0<=new_delay<=60 or new_delay>delay:
                    raise ValueError("delay")
                if fee_assumption(m)[0]!=fee_assumption(refreshed)[0]:
                    raise ValueError("fee_changed")
            updated=epoch(refreshed.get("updatedAt"))
            if updated is None or not 0<=now-updated<=180:
                raise ValueError("metadata")
            f=trial(refreshed,book,asset,cap,p,signal,now)
            values=(f["shares"],f["total_cost"],f["fees"])
            status="filled"

        except exec_errors as exc:
            status="rejected_"+type(exc).__name__
            reason=str(exc) if isinstance(exc,ValueError) else type(exc).__name__
        return status,values,now-signal if now is not None else None,reason

    # Only network calls and pure calculations run on workers. SQLite stays on the owner thread.
    with ThreadPoolExecutor(max_workers=12) as pool:
        for m in markets:
            try:
                a=audit_market(m,clock())
                start=epoch(m.get("gameStartTime"))
                if not a["pass"] or not start:
                    continue
                pair=match(a["outcomes"],start,games)
                if not pair:
                    continue
                counts["matched"]+=1
                event,condition,asset=a["event_id"],a["condition_id"],a["asset_ids"][0]
                if db.execute("SELECT 1 FROM predictions WHERE event=? OR condition=?",(event,condition)).fetchone():
                    counts["already_frozen"]+=1
                    continue
                book=api.book(asset)
                now=clock()
                updated=epoch(m.get("updatedAt"))
                if (updated is None or not 0<=now-updated<=180) and refresh is not None:
                    slug=m.get("slug")
                    if not slug:
                        counts["missing_slug"]+=1
                        continue
                    refreshed=refresh(slug)
                    if not refreshed:
                        counts["market_missing"]+=1
                        continue
                    # The decision cannot predate receipt of the refreshed metadata.
                    now=clock()
                    refreshed=normalize_gamma_times(refreshed)
                    a_fresh=audit_market(refreshed,now)
                    new_start=epoch(refreshed.get("gameStartTime"))
                    if (not a_fresh["pass"] or not new_start
                            or any(a_fresh[k]!=a[k] for k in ("condition_id","event_id","asset_ids","outcomes","rules_hash"))
                            or abs(new_start-epoch(pair[0]["commence_time"]))>900):
                        counts["market_changed"]+=1
                        continue
                    m,a,start=refreshed,a_fresh,new_start
                    updated=epoch(m.get("updatedAt"))
                cutoff=min(start,epoch(pair[0]["commence_time"]))
                if cutoff-now<=300 or updated is None or not 0<=now-updated<=180:
                    counts["timing_or_metadata"]+=1
                    continue
                mid,cap=book_price(book,asset,condition,now)
                if not .1<=mid<=.9:
                    counts["extreme_mid"]+=1
                    continue
                consensus=compare(pair,now)
                if consensus["status"]!="OK":
                    counts[consensus["status"]]+=1
                    continue
                p=consensus["fair_prob_a"]
                identity=(event,condition,asset,a["outcomes"][0],a["rules_hash"],start)
                rev=reversal(history,identity,now,mid)
                evidence=json.dumps(dict(rules=a["rules_hash"],provider=pair[0]["id"],
                    book_source=epoch(book["timestamp"]),ask=str(cap),consensus=consensus))
                eligible=decimal(p)>=cap*decimal("1.02")
                with db:
                    db.execute("""INSERT INTO predictions(event,condition,asset,outcome,start,frozen,mid,
                        external,reversal,evidence,execution) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                        (*identity[:4],start,now,mid,p,rev,evidence,"pending" if eligible else "no_edge"))
                counts["enrolled"]+=1
                if eligible:
                    pending.append((event,pool.submit(execute,m,a,asset,cap,p,now)))
            except exec_errors as exc:
                counts["skip_"+type(exc).__name__]+=1
        for event,future in pending:
            status,values,latency,reason=future.result()
            counts["simulated" if status=="filled" else status]+=1
            with db:
                db.execute("INSERT OR IGNORE INTO trial_log VALUES(?,?,?)",(event,latency,reason))
                db.execute("UPDATE predictions SET execution=?,shares=?,cost=?,fees=? WHERE event=?",
                           (status,*values,event))
    return dict(counts)


def report(db):
    rows=list(db.execute("SELECT * FROM predictions"))
    binary=[r for r in rows if r["payout"] in (0,1)]
    matched=[r for r in binary if r["reversal"] is not None]
    done=[r for r in rows if r["execution"]=="filled" and r["payout"] is not None]
    cost=sum(decimal(r["cost"]) for r in done)
    pnl=sum(decimal(r["shares"])*decimal(r["payout"]) for r in done)-cost
    return dict(mode="PROVISIONAL_RESEARCH",events=len(rows),external=score(binary,"external"),
        matched={k:score(matched,k) for k in ("external","reversal")},
        execution=dict(Counter(r["execution"] for r in rows)),settled_trials=len(done),
        net_pnl=str(pnl) if done else None,settled_cost_roi=float(pnl/cost) if cost else None)


def cycle(root,db,api):
    with closing(reader(root/"nba-feed-v1.sqlite3")) as feed:
        r=feed.execute("SELECT at,games FROM calls WHERE games IS NOT NULL ORDER BY at DESC LIMIT 1").fetchone()
    if not r or not 0<=time.time()-r["at"]<=120:
        return {"status":"waiting for fresh feed"}
    markets,_=discover(fetch,time.time())
    if time.time()-r["at"]>120:
        return {"status":"feed expired during discovery"}
    with closing(reader(root/"nba-observations-v1.sqlite3")) as history:
        return scan(db,history,markets,json.loads(r["games"]),api,refresh=market_by_slug)


def wait_for_feed(root, seconds=30, clock=time.time, sleep=time.sleep, monotonic=time.monotonic):
    """Wake the waiting worker on a committed payload, never on a quota reservation."""
    deadline = monotonic() + seconds
    try:
        with closing(reader(root / "nba-feed-v1.sqlite3")) as feed:
            feed.execute("PRAGMA busy_timeout=100")
            while monotonic() < deadline:
                row = feed.execute(
                    "SELECT at FROM calls WHERE games IS NOT NULL ORDER BY at DESC LIMIT 1"
                ).fetchone()
                if row and 0 <= clock() - row["at"] <= 120:
                    return
                sleep(max(0, min(1, deadline - monotonic())))
    except sqlite3.Error:
        # Preserve normal cadence on a missing or busy feed.
        sleep(max(0, deadline - monotonic()))


def lab_errors(root):
    for name in ("moderate","experimental","control"):
        with closing(reader(root/("lab-"+name+".sqlite3"))) as db:
            for row in db.execute("SELECT started_at,summary FROM scan_runs WHERE status='error' ORDER BY started_at DESC LIMIT 5"):
                msg=str(json.loads(row["summary"]).get("error","")).lower()
                kinds=("timed out","ssl","connection reset","name resolution","http error 429",
                       "http error 403","http error 5","database is locked","invalid","urlopen")
                print(name,row["started_at"],next((k for k in kinds if k in msg),"unclassified"))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["run","report","errors"])
    parser.add_argument("--loop",action="store_true")
    parser.add_argument("--folder",default="~/TrackerResearch")
    args=parser.parse_args()
    root=Path(args.folder).expanduser()
    if args.action=="errors":
        return lab_errors(root)
    path=root/"nba16.sqlite3"
    if args.action=="report":
        with closing(reader(path)) as db:
            print(json.dumps(report(db),indent=2))
        return
    api=PublicData(fetch)
    with closing(sqlite3.connect(path)) as db:
        db.row_factory=sqlite3.Row
        db.executescript(SCHEMA)
        n=0
        while True:
            try:
                result=cycle(root,db,api)
                if n%60==0:
                    result["settlements"]=settle(db,api)
            except (OSError,ValueError,sqlite3.Error) as exc:
                result={"error":type(exc).__name__}
            with db:
                db.execute("INSERT INTO runs VALUES(?,?)",(time.time(),json.dumps(result)))
            if n%10==0 or "status" not in result:
                print(time.strftime("%H:%M:%S"),json.dumps(result),flush=True)
            if not args.loop:
                break
            n+=1
            if result.get("status") == "waiting for fresh feed":
                wait_for_feed(root)
            else:
                time.sleep(30)


if __name__=="__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
