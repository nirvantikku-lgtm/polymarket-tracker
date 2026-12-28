"""Independent NBA quote history and optional verified sportsbook comparison. No orders."""
import argparse
from collections import Counter
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import time

from forward15 import score, settle
from main import fetch
from nba_scan import discover
from odds import consensus, read_quotes
from research import PublicData, audit_market, epoch, validate_book

SCHEMA = """
CREATE TABLE IF NOT EXISTS quotes(
 event TEXT, condition TEXT, asset TEXT, outcome TEXT, rules TEXT, start REAL,
 source REAL, received REAL, bid TEXT, ask TEXT, mid REAL, evidence TEXT,
 PRIMARY KEY(condition,asset,source));
CREATE TABLE IF NOT EXISTS predictions(
 event TEXT PRIMARY KEY, condition TEXT, asset TEXT, outcome TEXT, rules TEXT,
 start REAL, frozen REAL, mid REAL, external REAL, source REAL, payout REAL, verified REAL);
"""


def scan(db, markets, api, odds=(), clock=time.time):
    stats = Counter(evaluated=len(markets), new_quotes=0, new_pairs=0)
    for i in range(0,len(markets),50):
        batch = markets[i:i+50]
        candidates = []
        for m in batch:
            a = audit_market(m,clock())
            start = epoch(m.get("gameStartTime"))
            if not a["pass"] or not start or start <= clock()+300:
                stats["audit_or_start"] += 1
                continue
            candidates.append((m,a,start))
        if not candidates:
            continue
        try:
            books = api.books(list(dict.fromkeys(a["asset_ids"][0] for _,a,_ in candidates)))
        except (ValueError,OSError,TypeError,AttributeError) as exc:
            stats["batch_failure_"+type(exc).__name__] += len(candidates)
            continue
        now = clock()
        with db:
            for m,a,start in candidates:
                event,condition,asset = a["event_id"],a["condition_id"],a["asset_ids"][0]
                book = books.get(asset)
                if not book:
                    stats["missing_book"] += 1
                    continue
                try:
                    bids,asks = validate_book(book,asset,condition,now)
                except (ValueError,TypeError,AttributeError,ArithmeticError) as exc:
                    stats[str(exc) if isinstance(exc,ValueError) else "bad_book"] += 1
                    continue
                source = epoch(book["timestamp"])
                bid,ask = bids[0][0],asks[0][0]
                mid = float((bid+ask)/2)
                if source>now or start<=now+300:
                    stats["invalid_time"] += 1
                    continue
                if ask-bid>Decimal(".03"):
                    stats["wide_spread"] += 1
                    continue
                if not .1<=mid<=.9:
                    stats["extreme_mid"] += 1
                    continue
                if not 0<=now-epoch(m["updatedAt"])<=180:
                    stats["old_metadata"] += 1
                    continue
                identity = (event,condition,asset,a["outcomes"][0],a["rules_hash"],start)
                ext = consensus(a,odds,now) if odds else {"status":"missing","reason":"no_odds_file"}
                names = [q["bookmaker"].casefold() for q in ext.get("quotes",[])]
                if len(names)!=len(set(names)):
                    ext = {"status":"rejected","reason":"duplicate bookmaker"}
                cur = db.execute("INSERT OR IGNORE INTO quotes VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                                 (*identity,source,now,str(bid),str(ask),mid,json.dumps(ext)))
                if not cur.rowcount:
                    stats["duplicate_snapshot"] += 1
                    continue
                stats["new_quotes"] += 1
                if ext["status"]!="forecast":
                    stats[ext["reason"]] += 1
                    continue
                cur = db.execute("""INSERT OR IGNORE INTO predictions
                    (event,condition,asset,outcome,rules,start,frozen,mid,external,source)
                    VALUES(?,?,?,?,?,?,?,?,?,?)""",(*identity,now,mid,ext["probability"],source))
                stats["new_pairs"] += cur.rowcount
    return dict(stats)


def report(db):
    binary = list(db.execute("SELECT * FROM predictions WHERE payout IN (0,1)"))
    n,events = db.execute("SELECT COUNT(*),COUNT(DISTINCT event) FROM quotes").fetchone()
    return dict(quote_history=n,events=events,pairs=db.execute("SELECT COUNT(*) FROM predictions").fetchone()[0],
                matched_binary=score(binary,"external"),mode="FORECAST_ONLY")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["scan","report","settle"])
    parser.add_argument("--folder",required=True)
    parser.add_argument("--odds-file",help="Verified v0.7 two-way odds CSV, three independent groups")
    args=parser.parse_args()
    path=Path(args.folder).resolve()/"nba-baseline-v1.sqlite3"
    uri=path.as_uri()+("?mode=rwc" if args.action=="scan" else "?mode=ro" if args.action=="report" else "?mode=rw")
    with closing(sqlite3.connect(uri,uri=True)) as db:
        db.row_factory=sqlite3.Row
        api=PublicData(fetch)
        if args.action=="scan":
            odds=read_quotes(args.odds_file) if args.odds_file else []
            markets,stats=discover(fetch,time.time())
            db.executescript(SCHEMA)
            print(json.dumps(stats),flush=True)
            print(json.dumps(scan(db,markets,api,odds)))
        elif args.action=="settle":
            print(json.dumps(settle(db,api)))
        print(json.dumps(report(db),indent=2))
