"""Locked, forward-only probability experiments. Never enables trading."""
import json
import math
import random
import time
from collections import defaultdict
from research import canonical, fingerprint
from validation import metrics

DAY=86400
MIN_TRAIN=100
MIN_BINARY=100
MIN_COVERAGE=.80
MIN_DAYS=14
PROTOCOL="v0.8-fixed-forward-brier"
GRID=(0,.25,.5,.75,1)

SCHEMA="""
CREATE TABLE IF NOT EXISTS forecast_studies (
 strategy TEXT PRIMARY KEY, created_at REAL NOT NULL, enroll_until REAL NOT NULL,
 evaluate_at REAL NOT NULL, alpha REAL NOT NULL, protocol TEXT NOT NULL,
 specification TEXT NOT NULL, spec_hash TEXT NOT NULL, final_report TEXT
);
CREATE TRIGGER IF NOT EXISTS forecasts_no_reconfigure
BEFORE UPDATE ON shadow_forecasts
WHEN NEW.strategy != OLD.strategy OR NEW.event_id != OLD.event_id
 OR NEW.condition_id != OLD.condition_id OR NEW.asset_id != OLD.asset_id
 OR NEW.outcome != OLD.outcome OR NEW.observed_at != OLD.observed_at
 OR NEW.probability != OLD.probability OR NEW.baseline != OLD.baseline
 OR NEW.payload != OLD.payload
 OR (OLD.payout IS NOT NULL AND (NEW.payout IS NOT OLD.payout OR NEW.verified_at IS NOT OLD.verified_at OR NEW.settlement IS NOT OLD.settlement))
BEGIN SELECT RAISE(ABORT,'forecast is frozen'); END;
CREATE TRIGGER IF NOT EXISTS forecasts_no_delete
BEFORE DELETE ON shadow_forecasts
BEGIN SELECT RAISE(ABORT,'forecast cannot be deleted'); END;
CREATE TRIGGER IF NOT EXISTS studies_no_reconfigure
BEFORE UPDATE ON forecast_studies
WHEN NEW.strategy != OLD.strategy OR NEW.created_at != OLD.created_at
 OR NEW.enroll_until != OLD.enroll_until OR NEW.evaluate_at != OLD.evaluate_at
 OR NEW.alpha != OLD.alpha OR NEW.protocol != OLD.protocol
 OR NEW.specification != OLD.specification OR NEW.spec_hash != OLD.spec_hash
 OR OLD.final_report IS NOT NULL
BEGIN SELECT RAISE(ABORT,'study is locked'); END;
CREATE TRIGGER IF NOT EXISTS studies_no_delete
BEFORE DELETE ON forecast_studies
BEGIN SELECT RAISE(ABORT,'study cannot be deleted'); END;
"""

def init(ledger):
    ledger.db.executescript(SCHEMA)

def valid(r):
    try:
        return (isinstance(r["event_id"],str) and bool(r["event_id"])
                and all(math.isfinite(float(r[k])) for k in ("observed_at","probability","baseline"))
                and 0<float(r["probability"])<1 and 0<float(r["baseline"])<1)
    except (TypeError,ValueError,KeyError,OverflowError): return False

def binary_by(r,deadline):
    try:
        return (valid(r) and float(r["payout"]) in (0,1)
                and r["observed_at"]<=r["verified_at"]<deadline)
    except (TypeError,ValueError,KeyError,OverflowError): return False

def _forecast_rows(ledger,strategy,start=None,end=None):
    sql="SELECT * FROM shadow_forecasts WHERE strategy=?"
    params=[strategy]
    if start is not None: sql+=" AND observed_at>=?"; params.append(start)
    if end is not None: sql+=" AND observed_at<?"; params.append(end)
    return [dict(r) for r in ledger.db.execute(sql+" ORDER BY observed_at,event_id",params)]

def start_study(ledger,strategy,days=30,followup=30,mode="raw",now=None):
    now=time.time() if now is None else now
    if not strategy or len(strategy)>150 or not 14<=days<=90 or not 7<=followup<=90:
        raise ValueError("strategy required; enrollment 14–90 days, follow-up 7–90 days")
    if mode not in ("raw","shrink"): raise ValueError("invalid study mode")
    init(ledger)
    with ledger.tx():
        if ledger.db.execute("SELECT 1 FROM forecast_studies WHERE strategy=?",(strategy,)).fetchone():
            raise ValueError("strategy already registered; cannot restart or retune its study")
        train=[r for r in _forecast_rows(ledger,strategy,end=now) if binary_by(r,now)]
        alpha=1.
        if mode=="shrink":
            if len(train)<MIN_TRAIN: raise ValueError("shrink mode requires 100 prior verified binary events")
            alpha=min(GRID,key=lambda a:metrics(train,a)["brier"])
        spec={"protocol":PROTOCOL,"strategy":strategy,"created_at":now,"enroll_until":now+days*DAY,
              "evaluate_at":now+(days+followup)*DAY,"mode":mode,"alpha":alpha,
              "training_n":len(train) if mode=="shrink" else 0,
              "training_hash":fingerprint([{k:r[k] for k in ("event_id","observed_at","verified_at","probability","baseline","payout")} for r in train]) if mode=="shrink" else None,
              "primary_metric":"paired Brier difference vs contemporaneous market midpoint",
              "minimum_binary_events":MIN_BINARY,"minimum_binary_coverage":MIN_COVERAGE,
              "minimum_observation_days":MIN_DAYS,"bootstrap":"UTC day block; 2000 draws; exploratory 95% interval",
              "promotion":"none; research only"}
        digest=fingerprint(spec)
        ledger.db.execute("INSERT INTO forecast_studies VALUES(?,?,?,?,?,?,?,?,NULL)",
                          (strategy,now,spec["enroll_until"],spec["evaluate_at"],alpha,PROTOCOL,canonical(spec),digest))
    return {"status":"registered","specification":spec,"spec_hash":digest}

def day_gap_ci(rows,alpha):
    blocks=defaultdict(list)
    for r in rows:
        q,p,y=map(float,(r["baseline"],r["probability"],r["payout"]))
        blocks[int(r["observed_at"]//DAY)].append((q+alpha*(p-q)-y)**2-(q-y)**2)
    if len(blocks)<MIN_DAYS: return None
    aggregates=[(sum(v),len(v)) for v in blocks.values()]
    rng=random.Random(81027)
    estimates=[]
    for _ in range(2000):
        chosen=rng.choices(aggregates,k=len(aggregates))
        estimates.append(sum(x[0] for x in chosen)/sum(x[1] for x in chosen))
    estimates.sort()
    return [estimates[50],estimates[1949]]

def study_reports(ledger,strategy=None,now=None):
    now=time.time() if now is None else now
    init(ledger)
    with ledger.tx():
        studies=ledger.db.execute("SELECT * FROM forecast_studies WHERE strategy=?",(strategy,)).fetchall() if strategy else ledger.db.execute("SELECT * FROM forecast_studies ORDER BY created_at").fetchall()
        if strategy and not studies: raise ValueError("unknown study")
        reports=[]
        for s in studies:
            if s["final_report"] is not None:
                reports.append(json.loads(s["final_report"])); continue
            spec=json.loads(s["specification"])
            if fingerprint(spec)!=s["spec_hash"]: raise ValueError("study specification integrity failure")
            out={"strategy":s["strategy"],"specification":spec,"spec_hash":s["spec_hash"]}
            if now<s["evaluate_at"]:
                # No interim outcomes or metrics from this command.
                n=ledger.db.execute("SELECT count(*) FROM shadow_forecasts WHERE strategy=? AND observed_at>=? AND observed_at<?",
                      (s["strategy"],s["created_at"],min(now,s["enroll_until"]))).fetchone()[0]
                reports.append(dict(out,status="enrolling" if now<s["enroll_until"] else "awaiting_fixed_evaluation",enrolled=n,metrics_locked=True))
                continue
            rows=_forecast_rows(ledger,s["strategy"],s["created_at"],s["enroll_until"])
            resolved=[r for r in rows if binary_by(r,s["evaluate_at"])]
            invalid=sum(not valid(r) for r in rows)
            fractional=sum(1 for r in rows if valid(r) and r["payout"] is not None and
                           r["verified_at"] is not None and r["observed_at"]<=r["verified_at"]<s["evaluate_at"] and 0<float(r["payout"])<1)
            coverage=len(resolved)/len(rows) if rows else 0
            n_days=len({int(r["observed_at"]//DAY) for r in resolved})
            m=metrics(resolved,s["alpha"])
            ci=day_gap_ci(resolved,s["alpha"])
            sufficient=len(resolved)>=MIN_BINARY and coverage>=MIN_COVERAGE and n_days>=MIN_DAYS and not invalid
            status="insufficient_evidence"
            if sufficient:
                status="positive_research_evidence" if ci is not None and ci[1]<0 and m["brier_skill"] is not None and m["brier_skill"]>0 else "no_clear_improvement"
            out.update(status=status,enrolled=len(rows),binary_resolved=len(resolved),invalid=invalid,
                       fractional_payouts=fractional,unresolved_or_late=len(rows)-len(resolved)-fractional-invalid,
                       binary_coverage=coverage,observation_days=n_days,metrics=m,paired_brier_gap_day_block_95pct=ci,
                       evaluated_as_of=s["evaluate_at"],finalized_at=now,
                       cohort_hash=fingerprint([{k:r[k] for k in ("event_id","observed_at","probability","baseline")} for r in rows]),
                       note="Fixed deadline; late settlements never change final metrics. Day blocks do not eliminate all cross-day event dependence or multiple-study selection. Direct database access or public results can reveal outcomes; do not tune on ongoing studies. No trading authorization.")
            ledger.db.execute("UPDATE forecast_studies SET final_report=? WHERE strategy=?",(canonical(out),s["strategy"]))
            reports.append(out)
    return {"studies":reports,"mode":"FORECAST_ONLY"}
