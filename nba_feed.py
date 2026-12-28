"""Quota-limited NBA odds and price comparison. Unverified rules, diagnostic only."""
import argparse
from contextlib import closing
from decimal import Decimal
from getpass import getpass
import json
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlencode
from urllib.request import urlopen

from main import fetch
from nba_scan import discover
from research import audit_market, epoch, PublicData, validate_book
from sports_odds import build_consensus

URL="https://api.the-odds-api.com/v4/sports/basketball_nba/odds/?"
SCHEMA="""
CREATE TABLE IF NOT EXISTS calls(at REAL PRIMARY KEY, remaining INTEGER, games TEXT);
CREATE TABLE IF NOT EXISTS observations(at REAL, event TEXT, details TEXT);
"""


def reserve(db,now):
    # Charge attempts before network access, even across restarts and timeouts.
    with db:
        db.execute("BEGIN IMMEDIATE")
        n,last=db.execute("SELECT count(*),max(at) FROM calls WHERE at>?",(now-31*86400,)).fetchone()
        if n>=372 or (last is not None and now-last<7200):
            return False
        db.execute("INSERT INTO calls(at) VALUES(?)",(now,))
    return True


def match(names,start,games):
    def same(team,full):
        return bool(team.strip()) and (" "+full.lower()).endswith(" "+team.strip().lower())
    found=[]
    for g in games:
        t=epoch(g.get("commence_time"))
        if not t or abs(t-start)>900 or g.get("sport_key")!="basketball_nba":
            continue
        home,away=g["home_team"],g["away_team"]
        for a,b in ((home,away),(away,home)):
            if same(names[0],a) and same(names[1],b):
                found.append((g,a,b))
    return found[0] if len(found)==1 else None


def compare(pair,now):
    game,a,b=pair
    quotes=[]
    for bm in game.get("bookmakers",[]):
        for market in bm.get("markets",[]):
            outcomes=market.get("outcomes",[])
            if market.get("key")!="h2h" or len(outcomes)!=2:
                continue
            prices={o["name"]:o["price"] for o in outcomes}
            stamp=epoch(market.get("last_update") or bm.get("last_update"))
            if set(prices)=={a,b} and stamp and stamp<=now:
                quotes.append(dict(bookmaker=bm.get("key"),source_at=stamp,
                                   odds_a=prices[a],odds_b=prices[b]))
    return build_consensus(quotes,now,min_books=3,max_odds_age=120)


def cycle(db,key):
    markets,_=discover(fetch,time.time())
    now=time.time()
    candidates=[m for m in markets if 300<epoch(m["gameStartTime"])-now<=86400]
    if not candidates:
        return {"status":"no upcoming games within 24h; no request"}
    if not reserve(db,now):
        return {"status":"local budget or two-hour cooldown; no request"}
    query=urlencode(dict(apiKey=key,regions="us",markets="h2h",oddsFormat="decimal"))
    with urlopen(URL+query,timeout=15) as response:
        games=json.load(response)
        remaining=response.headers.get("x-requests-remaining")
    if not isinstance(games,list):
        raise ValueError("invalid provider response")
    with db:
        db.execute("UPDATE calls SET remaining=?,games=? WHERE at=?",
                   (remaining,json.dumps(games),now))
    api=PublicData(fetch)
    rows=[]
    for m in candidates:
        audit=audit_market(m,time.time())
        start=epoch(m["gameStartTime"])
        if not audit["pass"]:
            continue
        pair=match(audit["outcomes"],start,games)
        if not pair:
            continue
        game,a,b=pair
        asset=audit["asset_ids"][0]
        row=dict(team=a,opponent=b,condition=audit["condition_id"],rules=audit["rules_hash"],
                 provider_event=game["id"],status="invalid_book")
        try:
            book=api.book(asset)
            at=time.time()
            bids,asks=validate_book(book,asset,audit["condition_id"],at)
            if (epoch(book["timestamp"])>at or min(start,epoch(game["commence_time"]))<=at+300
                    or not 0<=at-epoch(m["updatedAt"])<=180
                    or asks[0][0]-bids[0][0]>Decimal(".03")):
                row["status"]="timing_metadata_or_spread"
            else:
                result=compare(pair,at)
                mid=float((asks[0][0]+bids[0][0])/2)
                row.update(status=result["status"],book_count=result.get("book_count"),
                           midpoint=mid,received=at,source=epoch(book["timestamp"]))
                if result["status"]=="OK":
                    row.update(consensus=result["fair_prob_a"])
        except (ValueError,OSError,TypeError,KeyError,ArithmeticError):
            row["status"]="unavailable_or_invalid_data"
        rows.append(row)
        with db:
            db.execute("INSERT INTO observations VALUES(?,?,?)",(now,audit["event_id"],json.dumps(row)))
    return dict(mode="PROVISIONAL_ONLY",remaining=remaining,games=len(games),matched=len(rows),rows=rows)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loop",action="store_true",help="Repeat every two hours")
    args=parser.parse_args()
    key=getpass("Odds API key (hidden): ").strip()
    if not key:
        return
    root=Path.home()/"TrackerResearch"
    root.mkdir(exist_ok=True)
    with closing(sqlite3.connect(root/"nba-feed-v1.sqlite3")) as db:
        db.executescript(SCHEMA)
        while True:
            try:
                print(json.dumps(cycle(db,key),indent=2),flush=True)
            except Exception as exc:
                print("Stopped:",type(exc).__name__,getattr(exc,"code",""),flush=True)
                raise SystemExit(1) from None
            if not args.loop:
                return
            time.sleep(7200)


if __name__=="__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
