"""One-shot NBA winner market discovery for forward15; no orders."""
import argparse
from collections import Counter
from contextlib import closing
import json
import re
import time
from urllib.parse import urlencode

from forward15 import capture, connect, read_quotes
from main import GAMMA, fetch
from research import PublicData, audit_market, epoch


def normalize_gamma_times(market):
    """Gamma sometimes emits an hour-only UTC offset unsupported by Python 3.10."""
    normalized = dict(market)
    for field in ("gameStartTime", "updatedAt"):
        stamp = market.get(field)
        if isinstance(stamp, str) and re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[ T][0-9]{2}:[0-9]{2}:[0-9]{2}([.][0-9]+)?[+]00", stamp
        ):
            normalized[field] = stamp + ":00"
    return normalized


def discover(get, now, pages=10):
    stats, markets, cursors = Counter(), {}, set()
    params = dict(tag_id=745, closed="false", limit=50)
    for _ in range(pages):
        page = get(GAMMA+"/events/keyset?"+urlencode(params),
                   headers={"Accept":"application/json"})
        rows = page.get("events", page.get("data")) if isinstance(page,dict) else page
        if not isinstance(rows,list):
            raise ValueError("Unexpected events response")
        stats["pages"] += 1
        stats["events"] += len(rows)
        for event in rows:
            if not event.get("id") or event.get("live") or event.get("ended"):
                stats["excluded_event"] += 1
                continue
            parent = {k:event.get(k) for k in ("id","description","resolutionSource")}
            for raw in event.get("markets") or []:
                if str(raw.get("sportsMarketType")).lower() != "moneyline":
                    stats["other_or_unknown_type"] += 1
                    continue
                raw = normalize_gamma_times(raw)
                start = epoch(raw.get("gameStartTime"))
                if not start or start <= now:
                    stats["missing_or_started"] += 1
                    continue
                stats["future_moneylines"] += 1
                m = dict(raw,events=[parent])
                a = audit_market(m,now)
                if not a["pass"]:
                    stats.update(a["issues"])
                    continue
                if {s.lower() for s in a["outcomes"]} == {"yes","no"}:
                    stats["generic_yes_no"] += 1
                    continue
                markets.setdefault(a["condition_id"],m)
        cursor = page.get("next_cursor") if isinstance(page,dict) else None
        if not cursor or cursor in cursors or not rows:
            break
        cursors.add(cursor)
        params["after_cursor"] = cursor
    stats["eligible"] = len(markets)
    return sorted(markets.values(),key=lambda m:epoch(m["gameStartTime"])),dict(stats)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--folder",required=True)
    parser.add_argument("--odds-file")
    args = parser.parse_args()
    odds = read_quotes(args.odds_file) if args.odds_file else []
    markets, stats = discover(fetch,time.time())
    print(json.dumps(stats,indent=2),flush=True)
    if markets:
        with closing(connect(args.folder)) as db:
            print(json.dumps(capture(db,markets,PublicData(fetch),odds),indent=2))
