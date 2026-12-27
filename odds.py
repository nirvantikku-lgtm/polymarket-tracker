"""External sportsbook shadow comparison; no external feed or trade execution."""
import csv
import math
from statistics import median
from pathlib import Path
from research import audit_market, epoch, decimal, validate_book, book_features
import time

STRATEGY="v0.7-external-consensus-shadow"
REQUIRED={"condition_id","asset_id","opposing_asset_id","rules_hash","bookmaker","bookmaker_group",
          "source_at","observed_at","decimal_odds_a","decimal_odds_b","match_verified"}


def read_quotes(path):
    with open(Path(path),newline="",encoding="utf-8-sig") as f:
        reader=csv.DictReader(f)
        if not REQUIRED.issubset(reader.fieldnames or []):
            raise ValueError("Missing odds CSV columns: "+", ".join(sorted(REQUIRED-set(reader.fieldnames or []))))
        return list(reader)


def devig(odds_a,odds_b):
    o1,o2=float(decimal(odds_a)),float(decimal(odds_b))
    if not (1<o1<=1000 and 1<o2<=1000): raise ValueError("invalid two-way decimal odds")
    q1,q2=1/o1,1/o2
    total=q1+q2
    if not 1<=total<=1.20: raise ValueError("overround outside declared 0–20% bounds")
    # Multiplicative and power method. Disagreement is a diagnostic, not a CI.
    lo,hi=1.,2.
    while q1**hi+q2**hi>1: hi*=2
    for _ in range(60):
        mid=(lo+hi)/2
        if q1**mid+q2**mid>1: lo=mid
        else: hi=mid
    return {"multiplicative":q1/total,"power":q1**((lo+hi)/2),"overround":total-1}


def consensus(a,rows,now,max_age=120):
    if not a["pass"]: return {"status":"rejected","reason":"market audit failed"}
    latest={}; rejected=0
    for row in rows:
        if row.get("condition_id","").lower()!=str(a["condition_id"]).lower(): continue
        try:
            # Operator-reviewed exact two-way match; this flag isn't proof that
            # an external provider's market or settlement rules were identical.
            if row.get("match_verified","").lower()!="true" or row.get("rules_hash")!=a["rules_hash"]:
                raise ValueError("rules/match not verified")
            asset,opposite=a["asset_ids"]
            if row.get("asset_id")!=asset or row.get("opposing_asset_id")!=opposite: raise ValueError("wrong outcomes")
            source,observed=epoch(row.get("source_at")),epoch(row.get("observed_at"))
            if source is None or observed is None or not now-max_age<=source<=observed<=now:
                raise ValueError("stale, future, or inconsistent timestamp")
            group=row.get("bookmaker_group","").strip().lower()
            book=row.get("bookmaker","").strip()
            if not group or not book: raise ValueError("missing source")
            p=devig(row["decimal_odds_a"],row["decimal_odds_b"])
            # one most recently seen record per nominated ownership/feed group.
            prev=latest.get(group)
            if prev is None or observed>prev["observed_at"]:
                latest[group]=dict(p,bookmaker=book,group=group,source_at=source,observed_at=observed)
        except (ValueError,TypeError,KeyError,ArithmeticError):
            rejected+=1
    if len(latest)<3: return {"status":"rejected","reason":"fewer than three fresh declared independent groups","groups":len(latest),"rejected_rows":rejected}
    items=list(latest.values())
    p=median(x["multiplicative"] for x in items)
    alt=median(x["power"] for x in items)
    mad=median(abs(x["multiplicative"]-p) for x in items)
    if max(x["multiplicative"] for x in items)-min(x["multiplicative"] for x in items)>.10:
        return {"status":"rejected","reason":"bookmaker dispersion exceeds 10 points","groups":len(items),"rejected_rows":rejected}
    return {"status":"forecast","probability":p,"power_method_probability":alt,"method_difference":abs(p-alt),"mad":mad,
            "groups":len(items),"rejected_rows":rejected,"quotes":items}


def compare_external(ledger,api,markets,rows,max_age=120):
    if not 5<=max_age<=300: raise ValueError("odds max age must be 5–300s")
    now=time.time()
    known=ledger.forecast_events(STRATEGY); candidates=[]; results=[]
    wanted={r.get("condition_id","").lower() for r in rows}
    seen=set(known)
    for m in markets:
        if str(m.get("conditionId","")).lower() not in wanted: continue
        a=audit_market(m,now); c=consensus(a,rows,now,max_age)
        r={"slug":m.get("slug"),"status":c["status"],"reason":c.get("reason")}
        if a["event_id"] in seen:
            r.update(status="skipped",reason="event already frozen"); results.append(r); continue
        if c["status"]=="forecast":
            seen.add(a["event_id"]); candidates.append((m,a,r))
        else: results.append(r)
    added=0
    for offset in range(0,len(candidates),30):
        batch=candidates[offset:offset+30]
        try: books=api.books([a["asset_ids"][0] for _,a,_ in batch])
        except Exception as exc:
            results.extend(dict(r,status="rejected",reason=str(exc)) for _,_,r in batch); continue
        observed=time.time()
        for m,a,r in batch:
            try:
                # Re-evaluate source freshness at book receipt, not pre-fetch time.
                c=consensus(a,rows,observed,max_age)
                if c["status"]!="forecast": raise ValueError(c["reason"])
                asset=a["asset_ids"][0]; raw=books[asset]
                bid,ask=validate_book(raw,asset,a["condition_id"],observed); f=book_features(bid,ask)
                if decimal(f["spread"])>decimal(".03"): raise ValueError("wide market spread")
                p={"slug":m["slug"],"question":m.get("question"),"side_index":0,"side":a["outcomes"][0],
                   "entry_price":float(f["mid"]),"ev":{"model_prob_conservative":c["probability"]},"external_consensus":c,
                   "book_features":f,"quote_received_at":observed,"quote_timestamp":raw["timestamp"]}
                added+=ledger.add_forecasts(STRATEGY,observed,[(p,a)])
                r.update(status="frozen_forecast",probability=c["probability"],market_midpoint=float(f["mid"]),groups=c["groups"])
            except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
                r.update(status="rejected",reason=str(exc))
            results.append(r)
    return {"mode":"FORECAST_ONLY","frozen":added,"results":results,
            "note":"Requires user/provider-supplied real, time-stamped odds and verified contract matching. Declared book groups are not independently audited. Normalization and power methods estimate no-vig probabilities; they do not establish trading edge."}
