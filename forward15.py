"""Prospective two-way sports forecast experiment. No portfolio or order access."""
import argparse
from decimal import Decimal
from collections import Counter
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import time

from odds import consensus, read_quotes
from research import PublicData, audit_market, epoch, validate_book
from validation import metrics, brier_gap_ci

DB = "sports-shadow-v015.sqlite3"


def connect(folder, readonly=False):
    path = Path(folder).resolve() / DB
    db = sqlite3.connect(path.as_uri() + ("?mode=ro" if readonly else "?mode=rwc"), uri=True)
    db.row_factory = sqlite3.Row
    if not readonly:
        db.execute("""CREATE TABLE IF NOT EXISTS predictions(
            event TEXT PRIMARY KEY, condition TEXT, asset TEXT, outcome TEXT,
            rules TEXT, start REAL, frozen REAL, mid REAL, momentum REAL,
            reversal REAL, external REAL, evidence TEXT, close_mid REAL,
            close_at REAL, payout REAL, verified REAL)""")
    return db


def score(rows, key):
    pairs = [dict(probability=r[key], baseline=r["mid"], payout=r["payout"]) for r in rows]
    return dict(metrics(pairs), paired_brier_gap_95=brier_gap_ci(pairs))


def report(db):
    rows = list(db.execute("SELECT * FROM predictions ORDER BY frozen,event"))
    binary = [r for r in rows if r["payout"] in (0, 1)]
    external = [r for r in binary if r["external"] is not None]
    closed = [r for r in rows if r["close_at"] is not None]
    # Fixed expanding-window calibration. Only outcomes available before each prediction.
    calibrated = []
    for r in external:
        past = [p for p in external if p["verified"] < r["frozen"]]
        if len(past) < 50:
            continue
        def loss(a):
            return sum((p["mid"] + a*(p["external"]-p["mid"]) - p["payout"])**2 for p in past)
        alpha = min((0, .25, .5, .75, 1), key=loss)
        calibrated.append(dict(r, blend=r["mid"]+alpha*(r["external"]-r["mid"])))
    return dict(mode="FORECAST_ONLY", enrolled=len(rows), binary=len(binary),
                unresolved=sum(r["payout"] is None for r in rows),
                fractional=len(rows)-len(binary)-sum(r["payout"] is None for r in rows),
                all_matched={k:score(binary,k) for k in ("momentum","reversal")},
                sportsbook_matched={k:score(external,k) for k in ("external","momentum","reversal")},
                walk_forward={k:score(calibrated,k) for k in ("external","blend")},
                scheduled_proxy_count=len(closed),
                avg_mid_move_in_momentum_direction=(
                    sum((r["close_mid"]-r["mid"])*(1 if r["momentum"]>r["mid"] else -1)
                        for r in closed)/len(closed) if closed else None),
                note="Exploratory only. Every score includes its own matched midpoint. No P&L or true CLV.")


def capture(db, markets, api, odds=(), clock=time.time):
    counts = Counter(enrolled=0)
    for m in markets:
        counts["evaluated"] += 1
        try:
            now = clock()
            start = epoch(m.get("gameStartTime"))
            a = audit_market(m, now)
            if not a["pass"] or not start or start <= now:
                counts["ineligible"] += 1
                continue
            event = a["event_id"]
            existing = db.execute("SELECT * FROM predictions WHERE event=?", (event,)).fetchone()
            condition, asset, outcome = a["condition_id"], a["asset_ids"][0], a["outcomes"][0]
            identity = (condition,asset,outcome,a["rules_hash"],start)
            if existing:
                if (existing["close_at"] is not None or start-now>300 or
                    tuple(existing[k] for k in ("condition","asset","outcome","rules","start")) != identity):
                    continue
            else:
                if start-now <= 300:
                    counts["too_late"] += 1
                    continue
                raw_change = m.get("oneHourPriceChange")
                if raw_change is None:
                    counts["missing_hourly_change"] += 1
                    continue
                try:
                    change = float(raw_change)
                    if not math.isfinite(change) or isinstance(raw_change, bool):
                        raise ValueError
                except (TypeError, ValueError):
                    counts["invalid_hourly_change"] += 1
                    continue
                if not .02 < abs(change) <= .15:
                    counts["outside_momentum_experiment"] += 1
                    continue
            book = api.book(asset)
            now = clock()
            bids, asks = validate_book(book,asset,condition,now)
            source = epoch(book["timestamp"])
            if source > now or now >= start or asks[0][0]-bids[0][0] > Decimal(".03"):
                reason = ("future_book" if source > now else
                          "started_during_fetch" if now >= start else "spread_over_3pts")
                counts[reason] += 1
                continue
            mid = float((bids[0][0]+asks[0][0])/2)
            if existing:
                if start-300 <= source < start and source > existing["frozen"]:
                    with db:
                        cur = db.execute("""UPDATE predictions SET close_mid=?,close_at=?
                            WHERE event=? AND close_at IS NULL""",(mid,source,event))
                    counts["proxies"] += cur.rowcount
                continue
            if (start-now <= 300 or not .1 <= mid <= .9 or
                    not 0 <= now-epoch(m["updatedAt"]) <= 180):
                counts["entry_gate"] += 1
                continue
            shift = math.copysign(.5*abs(change)-.01, change)
            ext = consensus(a,odds,now)
            if ext["status"] == "forecast":
                names = [q["bookmaker"].strip().casefold() for q in ext["quotes"]]
                if len(set(names)) != len(names):
                    ext = dict(status="rejected",reason="duplicate bookmaker across groups")
            evidence = json.dumps(dict(external=ext,book_source=source,change=change,
                                       metadata_source=m["updatedAt"],slug=a["slug"]))
            with db:
                cur = db.execute("""INSERT INTO predictions
                    (event,condition,asset,outcome,rules,start,frozen,mid,momentum,reversal,external,evidence)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(event) DO NOTHING""",
                    (event,*identity,now,mid,mid+shift,mid-shift,ext.get("probability"),evidence))
            counts["enrolled"] += cur.rowcount
            counts[ext.get("reason","sportsbook_matched")] += cur.rowcount
        except (ValueError,TypeError,KeyError,ArithmeticError,OSError,AttributeError) as exc:
            reason = str(exc)
            if reason in {"stale or missing order-book timestamp", "empty or crossed book",
                          "order-book identity mismatch", "missing book levels", "invalid order book level"}:
                counts[reason] += 1
            else:
                counts["skipped_"+type(exc).__name__] += 1
    return dict(counts)


def settle(db, api, clock=time.time):
    pending = list(db.execute("SELECT * FROM predictions WHERE payout IS NULL AND start<=?",(clock(),)))
    counts = Counter(pending=len(pending))
    for i in range(0,len(pending),50):
        batch = pending[i:i+50]
        try:
            payouts = api.final_payouts([(r["asset"],r["condition"],r["outcome"]) for r in batch])
        except (ValueError,OSError,ArithmeticError):
            counts["failed_batches"] += 1
            continue
        with db:
            for r in batch:
                result = payouts.get(r["asset"])
                if result:
                    cur = db.execute("""UPDATE predictions SET payout=?,verified=?
                        WHERE event=? AND payout IS NULL""",(float(result["payout"]),clock(),r["event"]))
                    counts["verified"] += cur.rowcount
    return dict(counts)


if __name__ == "__main__":
    from main import fetch, top_markets
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action",choices=["scan","report","settle"])
    parser.add_argument("--folder",default=".")
    parser.add_argument("--odds-file")
    args = parser.parse_args()
    with closing(connect(args.folder,args.action=="report")) as db:
        api = PublicData(fetch)
        if args.action=="scan":
            odds = read_quotes(args.odds_file) if args.odds_file else []
            result = capture(db,top_markets(200),api,odds)
        elif args.action=="settle":
            result = settle(db,api)
        else:
            result = report(db)
        print(json.dumps(result,indent=2))
