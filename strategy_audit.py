"""Read-only matched-event strategy attribution for local paper research."""
from __future__ import annotations

import json
import math
import random
import sqlite3
import time
from collections import defaultdict
from pathlib import Path

from research import decimal

STRATEGY_NAMES = {
    "v0.9-lab-momentum-015": "Moderate",
    "v0.9-lab-momentum-005": "Experimental",
    "v0.9-lab-no-edge-control": "Control",
}
MIN_SETTLED_WARNING = 30


def _ro(path):
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(str(path))
    db = sqlite3.connect("file:" + path.as_posix() + "?mode=ro", uri=True, timeout=1)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def _table(db, table):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone() is not None


def _load_portfolio(path, name):
    try:
        db = _ro(path)
    except FileNotFoundError:
        return {"name": name, "status": "missing_database", "trades": [], "warnings": ["database missing"]}
    except sqlite3.Error:
        return {"name": name, "status": "unavailable", "trades": [], "warnings": ["database unavailable"]}
    try:
        if not _table(db, "signals"):
            return {"name": name, "status": "schema_unavailable", "trades": [], "warnings": ["signals table missing"]}
        account = db.execute("SELECT initial_cash FROM account WHERE id=1").fetchone() if _table(db, "account") else None
        initial = float(account[0]) if account else None
        rows = db.execute("""SELECT id,status,decision,reason,event_id,condition_id,asset_id,outcome,
                            probability,baseline,fill,payout,settled_at,model_version,payload,observed_at
                            FROM signals ORDER BY observed_at,id""").fetchall()
        trades = []
        for raw in rows:
            r = dict(raw)
            payload = json.loads(r["payload"] or "{}")
            pick = payload.get("pick") or {}
            audit = payload.get("audit") or {}
            fill = json.loads(r["fill"]) if r["fill"] else None
            if fill is None:
                continue
            settled = r["status"] == "settled" and r["payout"] is not None
            cost = float(fill.get("total_cost", 0))
            shares = float(fill.get("shares", 0))
            payout = float(r["payout"]) if settled else None
            pnl = shares * payout - cost if settled else None
            features = fill.get("book_features") or pick.get("book_features") or {}
            ev_obj = pick.get("ev") or {}
            trades.append({
                "portfolio": name, "signal_id": r["id"], "model_version": r["model_version"],
                "event_id": str(r["event_id"]) if r["event_id"] is not None else None,
                "condition_id": str(r["condition_id"]) if r["condition_id"] else None,
                "market": str(pick.get("slug") or audit.get("slug") or r["condition_id"] or r["event_id"] or "unknown"),
                "question": pick.get("question"), "category": _category(pick),
                "side": str(r["outcome"] or pick.get("side") or ""), "status": r["status"],
                "settled": settled, "cost": cost, "shares": shares, "pnl": pnl,
                "entry": float(fill.get("average_price") or pick.get("entry_price") or 0),
                "spread": _float(features.get("spread")),
                "momentum": _float(pick.get("change_1h")),
                "predicted_ev": _float(fill.get("estimated_net_ev", ev_obj.get("ev_per_dollar"))),
                "probability": _float(r["probability"]), "baseline": _float(r["baseline"]),
                "payout": payout, "fees": _float(fill.get("fees")),
                "slippage_points": _float(fill.get("slippage_vs_signal_points")),
                "fill": fill, "payload": payload, "settled_at": r["settled_at"],
            })
        # Read only the unlocked state of registered studies. Never inspect shadow labels
        # inside an active study's enrollment/evaluation window.
        studies = []
        if _table(db, "forecast_studies"):
            for row in db.execute("SELECT strategy,created_at,enroll_until,evaluate_at,final_report FROM forecast_studies"):
                if row["final_report"] is None:
                    studies.append({"strategy": row["strategy"], "status": "metrics_locked", "metrics_locked": True})
                else:
                    studies.append({"strategy": row["strategy"], "status": "finalized report exists", "metrics_locked": False})
        return {"name": name, "status": "available", "initial_balance": initial,
                "trades": trades, "studies": studies, "warnings": []}
    except (sqlite3.Error, ValueError, TypeError, KeyError, json.JSONDecodeError):
        return {"name": name, "status": "unavailable", "trades": [], "warnings": ["database schema/data unavailable"]}
    finally:
        db.close()


def _float(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def _category(pick):
    text = ((pick.get("question") or "") + " " + (pick.get("slug") or "")).lower()
    tests = {
        "sports": ("nfl", "nba", "mlb", "nhl", " vs", "spread", "over", "under", "soccer", "tennis", "hawks", "knicks"),
        "crypto": ("bitcoin", "btc", "ethereum", "crypto", "solana", "token"),
        "politics": ("trump", "election", "senate", "president", "veto", "congress"),
        "tech_ai": ("nvidia", "ornn", "h200", "h100", "openai", "jensen huang", "ai model"),
        "culture": ("elon musk", "tweets", "movie", "celebrity"),
    }
    for category, needles in tests.items():
        if any(needle in text for needle in needles):
            return category
    return "other"


def _score(trades):
    settled = [t for t in trades if t["settled"]]
    pnl = sum(t["pnl"] for t in settled)
    cost = sum(t["cost"] for t in settled)
    wins = sum(t["pnl"] > 0 for t in settled)
    losses = sum(t["pnl"] < 0 for t in settled)
    probs = [t for t in settled if t["probability"] is not None and t["baseline"] is not None and t["payout"] in (0, 1)]
    brier = sum((t["probability"] - t["payout"]) ** 2 for t in probs) / len(probs) if probs else None
    baseline_brier = sum((t["baseline"] - t["payout"]) ** 2 for t in probs) / len(probs) if probs else None
    log_loss = sum(_logloss(t["probability"], t["payout"]) for t in probs) / len(probs) if probs else None
    baseline_log_loss = sum(_logloss(t["baseline"], t["payout"]) for t in probs) / len(probs) if probs else None
    fees = sum(t["fees"] for t in trades)
    settled_fees = sum(t["fees"] for t in settled)
    return {"fills": len(trades), "settled": len(settled), "open": len(trades) - len(settled),
            "wins": wins, "losses": losses, "realized_pnl": round(pnl, 6),
            "settled_cost": round(cost, 6), "realized_roi": pnl / cost if cost else None,
            "fees_all_fills": round(fees, 6), "fees_settled": round(settled_fees, 6),
            "mean_slippage_points": _mean([t["slippage_points"] for t in trades if t["slippage_points"] is not None]),
            "model_brier": brier, "market_brier": baseline_brier,
            "brier_difference_model_minus_market": brier - baseline_brier if brier is not None and baseline_brier is not None else None,
            "model_log_loss": log_loss, "market_log_loss": baseline_log_loss,
            "calibration_n": len(probs),
            "warnings": [f"only {len(set(t['event_id'] for t in settled if t['event_id']))} settled events; below {MIN_SETTLED_WARNING}-event research minimum"] if len(set(t['event_id'] for t in settled if t['event_id'])) < MIN_SETTLED_WARNING else []}


def _logloss(p, y):
    p = min(1 - 1e-9, max(1e-9, p))
    return -(y * math.log(p) + (1 - y) * math.log(1 - p))


def _mean(values):
    return sum(values) / len(values) if values else None


def _group_breakdown(trades, key_fn):
    groups = defaultdict(list)
    for trade in trades:
        groups[key_fn(trade)].append(trade)
    result = {}
    for key, rows in sorted(groups.items(), key=lambda kv: str(kv[0])):
        settled = [r for r in rows if r["settled"]]
        s = _score(rows)
        s["settled_wins"] = sum(r["pnl"] > 0 for r in settled)
        result[str(key)] = s
    return result


def _bootstrap_event_roi(trades, *, draws=2000, seed=13013):
    """Deterministic event-cluster bootstrap CI for settled fee-adjusted ROI."""
    by_event = defaultdict(lambda: [0.0, 0.0])
    for trade in trades:
        if trade["settled"] and trade["event_id"]:
            by_event[trade["event_id"]][0] += trade["pnl"]
            by_event[trade["event_id"]][1] += trade["cost"]
    events = list(by_event.values())
    if len(events) < 2:
        return {"events": len(events), "ci95": None, "warning": "bootstrap needs at least 2 settled events"}
    rng = random.Random(seed)
    estimates = []
    for _ in range(draws):
        sample = [events[rng.randrange(len(events))] for _ in events]
        denominator = sum(x[1] for x in sample)
        if denominator:
            estimates.append(sum(x[0] for x in sample) / denominator)
    estimates.sort()
    if not estimates:
        return {"events": len(events), "ci95": None, "warning": "no bootstrap samples with settled cost"}
    lo = estimates[max(0, int(0.025 * len(estimates)))]
    hi = estimates[min(len(estimates)-1, int(0.975 * len(estimates)))]
    return {"events": len(events), "ci95": [lo, hi], "draws": len(estimates)}


def _matched_comparison(portfolios):
    names = [n for n in ("Moderate", "Experimental", "Control") if n in portfolios]
    out = {}
    indexes = {name: {t["market"]: t for t in portfolios[name]["trades"]} for name in names}
    for name in names:
        out[name] = {}
        for other in names:
            if name == other:
                continue
            shared = set(indexes[name]) & set(indexes[other])
            same = [m for m in shared if indexes[name][m]["side"].lower() == indexes[other][m]["side"].lower()]
            outcomes = [m for m in same if indexes[name][m]["settled"] and indexes[other][m]["settled"]]
            diffs = [indexes[name][m]["pnl"] - indexes[other][m]["pnl"] for m in outcomes]
            out[name][other] = {"shared_markets": len(shared), "same_side_markets": len(same),
                                "same_side_settled_pairs": len(outcomes),
                                "paired_pnl_difference_sum": round(sum(diffs), 6),
                                "same_side_examples": sorted(same)[:12],
                                "warning": "insufficient matched settlements" if len(outcomes) < MIN_SETTLED_WARNING else None}
    return out


def _closing_line_proxy(db, trades):
    if not trades or not _table(db, "observations"):
        return {"available": 0, "missing": len(trades), "rows": [],
                "note": "No recorded pre-event quote observations; missing is not inferred or backfilled."}
    ids = [t["signal_id"] for t in trades]
    placeholders = ",".join("?" for _ in ids)
    rows = db.execute(f"SELECT signal_id,observed_at,mid,bid,exit_value FROM observations WHERE horizon='pre_event' AND signal_id IN ({placeholders}) ORDER BY observed_at", ids).fetchall()
    byid = {r["signal_id"]: dict(r) for r in rows}
    result = []
    for trade in trades:
        obs = byid.get(trade["signal_id"])
        if obs is None:
            result.append({"market": trade["market"], "status": "missing_pre_event_quote"})
        else:
            result.append({"market": trade["market"], "status": "recorded_pre_event_quote",
                           "mid": obs["mid"], "bid": obs["bid"], "observed_at": obs["observed_at"]})
    return {"available": len(rows), "missing": len(trades)-len(rows), "rows": result,
            "note": "Recorded pre-event observation is only a closing-line proxy, not guaranteed true close."}


def _load_db(name, path):
    try:
        db = _ro(path)
    except FileNotFoundError:
        return {"name": name, "status": "missing_database", "trades": [], "warnings": ["database missing"]}, None
    except sqlite3.Error:
        return {"name": name, "status": "unavailable", "trades": [], "warnings": ["database unavailable"]}, None
    try:
        if not _table(db, "signals"):
            return {"name": name, "status": "schema_unavailable", "trades": [], "warnings": ["signals table missing"]}, db
        initial_row = db.execute("SELECT initial_cash FROM account WHERE id=1").fetchone() if _table(db, "account") else None
        initial = float(initial_row[0]) if initial_row else None
        raw = db.execute("SELECT * FROM signals WHERE fill IS NOT NULL ORDER BY observed_at,id").fetchall()
        trades=[]
        for row in raw:
            r=dict(row); payload=json.loads(r.get("payload") or "{}"); pick=payload.get("pick") or {}; fill=json.loads(r["fill"])
            features=fill.get("book_features") or pick.get("book_features") or {}
            ev=pick.get("ev") or {}
            settled=r.get("status")=="settled" and r.get("payout") is not None
            cost=float(fill.get("total_cost",0)); shares=float(fill.get("shares",0)); payout=float(r["payout"]) if settled else None
            trades.append({"portfolio":name,"signal_id":r["id"],"event_id":str(r.get("event_id") or ""),
                "condition_id":str(r.get("condition_id") or ""),"market":str(pick.get("slug") or r.get("condition_id") or r.get("event_id") or "unknown"),
                "question":pick.get("question"),"category":_category(pick),"side":str(r.get("outcome") or pick.get("side") or ""),
                "status":r.get("status"),"settled":settled,"cost":cost,"shares":shares,
                "pnl":shares*payout-cost if settled else None,"entry":_float(fill.get("average_price") or pick.get("entry_price")),
                "spread":_float(features.get("spread")),"momentum":_float(pick.get("change_1h")),
                "predicted_ev":_float(fill.get("estimated_net_ev",ev.get("ev_per_dollar"))),
                "probability":_float(r.get("probability")),"baseline":_float(r.get("baseline")),"payout":payout,
                "fees":_float(fill.get("fees")) or 0.0,"slippage_points":_float(fill.get("slippage_vs_signal_points")),
                "settled_at":r.get("settled_at")})
        return {"name":name,"status":"available","initial_balance":initial,"trades":trades,"warnings":[]}, db
    except (sqlite3.Error,ValueError,TypeError,KeyError,json.JSONDecodeError):
        db.close()
        return {"name":name,"status":"unavailable","trades":[],"warnings":["schema/data unavailable"]},None


def _ro(path):
    path=Path(path).expanduser().resolve()
    if not path.is_file(): raise FileNotFoundError(path)
    db=sqlite3.connect("file:"+path.as_posix()+"?mode=ro",uri=True,timeout=1)
    db.row_factory=sqlite3.Row; db.execute("PRAGMA query_only=ON")
    return db


def _table(db,name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None


def _float(v):
    try:
        f=float(v)
        return f if math.isfinite(f) else None
    except (TypeError,ValueError,OverflowError): return None


def _category(pick):
    text=((pick.get("question") or "")+" "+(pick.get("slug") or "")).lower()
    for cat, words in {"sports":("nfl","nba","vs.","spread","over","under","soccer"),"crypto":("bitcoin","btc","ethereum","crypto","solana"),"politics":("trump","election","senate","president","veto"),"tech_ai":("nvidia","ornn","h200","openai","jensen huang"),"culture":("elon musk","tweets","movie")}.items():
        if any(w in text for w in words): return cat
    return "other"


def _logloss(p,y):
    p=min(1-1e-9,max(1e-9,p))
    return -(y*math.log(p)+(1-y)*math.log(1-p))


def _mean(v): return sum(v)/len(v) if v else None


def _breakdown(trades, key_fn):
    groups=defaultdict(list)
    for t in trades: groups[key_fn(t)].append(t)
    result={}
    for key,rows in sorted(groups.items(),key=lambda x:str(x[0])):
        settled=[r for r in rows if r["settled"]]
        costs=sum(r["cost"] for r in settled); pnl=sum(r["pnl"] for r in settled)
        result[str(key)]={"fills":len(rows),"settled":len(settled),"wins":sum(r["pnl"]>0 for r in settled),
            "realized_pnl":round(pnl,6),"realized_roi":pnl/costs if costs else None,
            "avg_entry":_mean([r["entry"] for r in rows if r["entry"] is not None]),
            "avg_spread":_mean([r["spread"] for r in rows if r["spread"] is not None]),
            "avg_momentum":_mean([r["momentum"] for r in rows if r["momentum"] is not None]),
            "avg_predicted_ev":_mean([r["predicted_ev"] for r in rows if r["predicted_ev"] is not None]),
            "warning":f"small settled sample (n={len(settled)})" if len(settled)<MIN_SETTLED_WARNING else None}
    return result


def _portfolio_summary(portfolio, draws=1000, seed=7213):
    trades=portfolio["trades"]; settled=[t for t in trades if t["settled"]]
    total_cost=sum(t["cost"] for t in settled); pnl=sum(t["pnl"] for t in settled)
    forecasts=[t for t in settled if t["probability"] is not None and t["baseline"] is not None and t["payout"] in (0,1)]
    bm=_mean([(t["probability"]-t["payout"])**2 for t in forecasts]); qm=_mean([(t["baseline"]-t["payout"])**2 for t in forecasts])
    model_ll=_mean([_logloss(t["probability"],t["payout"]) for t in forecasts]); base_ll=_mean([_logloss(t["baseline"],t["payout"]) for t in forecasts])
    by_event=defaultdict(lambda:[0.0,0.0])
    for t in settled:
        if t["event_id"]: by_event[t["event_id"]][0]+=t["pnl"]; by_event[t["event_id"]][1]+=t["cost"]
    event_values=list(by_event.values()); ci=None
    if len(event_values)>=2:
        rng=random.Random(seed); estimates=[]
        for _ in range(draws):
            sample=[event_values[rng.randrange(len(event_values))] for _ in event_values]
            den=sum(x[1] for x in sample)
            if den: estimates.append(sum(x[0] for x in sample)/den)
        estimates.sort()
        ci=[estimates[int(.025*len(estimates))],estimates[min(len(estimates)-1,int(.975*len(estimates)))]] if estimates else None
    return {"status":portfolio["status"],"initial_balance":portfolio.get("initial_balance"),
        "settled_fills":len(settled),"open_fills":len(trades)-len(settled),"realized_pnl":round(pnl,6),
        "realized_roi":pnl/total_cost if total_cost else None,"wins":sum(t["pnl"]>0 for t in settled),
        "losses":sum(t["pnl"]<0 for t in settled),"total_fees":round(sum(t["fees"] for t in trades),6),
        "mean_slippage_points":_mean([t["slippage_points"] for t in trades if t["slippage_points"] is not None]),
        "model_brier":bm,"market_brier":qm,"model_minus_market_brier":bm-qm if bm is not None and qm is not None else None,
        "model_log_loss":model_ll,"market_log_loss":base_ll,"forecast_settled_n":len(forecasts),
        "event_bootstrap_realized_roi_ci95":ci,"event_count":len(event_values),
        "warnings":[f"insufficient sample: {len(event_values)} settled events (<{MIN_SETTLED_WARNING})"] if len(event_values)<MIN_SETTLED_WARNING else [],
        "by_category":_breakdown(trades,lambda t:t["category"]),
        "by_entry_price":_breakdown(trades,lambda t:"missing" if t["entry"] is None else f"{min(9,int(t['entry']*10))*10}-{(min(9,int(t['entry']*10))+1)*10}%"),
        "by_spread":_breakdown(trades,lambda t:"missing" if t["spread"] is None else f"{round(t['spread'],3):.3f}"),
        "by_momentum":_breakdown(trades,lambda t:"missing" if t["momentum"] is None else ("negative" if t["momentum"]<0 else "positive" if t["momentum"]>0 else "flat")),
        "by_predicted_ev":_breakdown(trades,lambda t:"missing" if t["predicted_ev"] is None else ("negative" if t["predicted_ev"]<0 else "0-5%" if t["predicted_ev"]<.05 else "5%+"))}


def audit(root, *, now=None, bootstrap_draws=1000):
    root=Path(root); now=time.time() if now is None else float(now)
    names={"Paper":root/"paper.sqlite3", "Moderate":root/"lab"/"lab-moderate.sqlite3",
           "Experimental":root/"lab"/"lab-experimental.sqlite3", "Control":root/"lab"/"lab-control.sqlite3"}
    portfolios={}; dbs={}
    try:
        for name,path in names.items():
            p,db=_load_db(name,path); portfolios[name]=p
            if db: dbs[name]=db
        output={name:_portfolio_summary(p,draws=bootstrap_draws,seed=7213+i) for i,(name,p) in enumerate(portfolios.items())}
        # Compare by canonical market identifier (slug/condition). Report matched and same-side sets.
        comparisons={}
        for a,b in (("Moderate","Experimental"),("Moderate","Control"),("Experimental","Control")):
            if a not in portfolios or b not in portfolios: continue
            ia={t["market"]:t for t in portfolios[a]["trades"]}; ib={t["market"]:t for t in portfolios[b]["trades"]}
            common=set(ia)&set(ib); same=[m for m in common if ia[m]["side"].lower()==ib[m]["side"].lower()]
            settled=[m for m in same if ia[m]["settled"] and ib[m]["settled"]]
            deltas=[ia[m]["pnl"]-ib[m]["pnl"] for m in settled]
            comparisons[f"{a}_vs_{b}"]={"shared_markets":len(common),"same_side":len(same),
                "different_side":len(common)-len(same),"same_side_settled_pairs":len(settled),
                "paired_realized_pnl_difference":round(sum(deltas),6),
                "warning":"insufficient matched settled sample" if len(settled)<MIN_SETTLED_WARNING else None}
        # New prospective studies that are still locked expose status only, never frozen labels.
        studies=[]
        if "Paper" in dbs and _table(dbs["Paper"],"forecast_studies"):
            for row in dbs["Paper"].execute("SELECT strategy,created_at,enroll_until,evaluate_at,final_report FROM forecast_studies"):
                if row["final_report"] is None:
                    studies.append({"strategy":row["strategy"],"status":"metrics_locked","metrics_locked":True})
                else:
                    studies.append({"strategy":row["strategy"],"status":"final_report_available","metrics_locked":False})
        closing={name:_closing_line_proxy(dbs[name],p["trades"]) if name in dbs else {"available":0,"missing":0,"note":"database unavailable"} for name,p in portfolios.items()}
        # Return only sanitized summaries, not trade payloads or arbitrary database content.
        return {"mode":"PAPER_RESEARCH_ATTRIBUTION","generated_at":time.strftime("%Y-%m-%dT%H:%M:%SZ",time.gmtime(now)),
                "portfolios":output,"comparisons":comparisons,"closing_line_proxy":closing,
                "locked_studies":studies,"control_explanation":_control_explanation(portfolios),
                "note":"All values are historical paper research. Open positions are excluded from realized P&L. Uncalibrated models, selection effects and small samples prevent causal strategy claims."}
    finally:
        for db in dbs.values(): db.close()


def _control_explanation(portfolios):
    if "Control" not in portfolios: return "Control ledger unavailable."
    c=portfolios["Control"]; reasons=[]
    for name in ("Moderate","Experimental"):
        if name not in portfolios: continue
        p=portfolios[name]
        shared=set(t["market"] for t in p["trades"]) & set(t["market"] for t in c["trades"])
        reasons.append(f"{name}: {len(shared)} shared markets with Control; differing market samples and side selection confound comparison.")
    return " ".join(reasons) + " Control uses event-hash side selection, not a momentum uplift; realized outperformance cannot be attributed to signal quality without a larger matched-event sample."
