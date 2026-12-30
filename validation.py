"""Prospective event-level shadow evaluation; never authorizes trades."""
import math
import random

MIN_TRAIN=50
MIN_TEST=30
LOG_LOSS_EPS=1e-6

def _clip(x): return max(LOG_LOSS_EPS,min(1-LOG_LOSS_EPS,x))

def metrics(rows,alpha=1.0):
    if not rows: return {"n":0,"brier":None,"log_loss":None,"baseline_brier":None,"brier_skill":None}
    predictions=[(float(r["baseline"])+alpha*(float(r["probability"])-float(r["baseline"])),float(r["baseline"]),float(r["payout"])) for r in rows]
    n=len(predictions)
    b=sum((p-y)**2 for p,_,y in predictions)/n
    baseline=sum((q-y)**2 for _,q,y in predictions)/n
    ll=lambda p,y: -(y*math.log(_clip(p))+(1-y)*math.log(1-_clip(p)))
    return {"n":n,"brier":b,"baseline_brier":baseline,"brier_skill":1-b/baseline if baseline else None,
            "log_loss":sum(ll(p,y) for p,_,y in predictions)/n,
            "baseline_log_loss":sum(ll(q,y) for _,q,y in predictions)/n}


def brier_gap_ci(rows,alpha=1.0,draws=1000):
    """Paired bootstrap on one frozen example per event, not on scan rows."""
    if len(rows)<MIN_TEST: return None
    differences=[(r["baseline"]+alpha*(r["probability"]-r["baseline"])-r["payout"])**2-(r["baseline"]-r["payout"])**2 for r in rows]
    rng=random.Random(20261227)
    n=len(differences)
    gaps=sorted(sum(rng.choices(differences,k=n))/n for _ in range(draws))
    return [gaps[int(.025*draws)],gaps[int(.975*draws)-1]]


def prospective_report(rows):
    resolved=[dict(r,probability=float(r["probability"]),baseline=float(r["baseline"]),payout=float(r["payout"]))
              for r in rows if r.get("payout") is not None and float(r["payout"]) in (0,1)]
    # At most one selected forecast per underlying event by construction.
    resolved.sort(key=lambda r:(r["observed_at"],r["event_id"]))
    buckets={}
    for r in resolved:
        k=min(9,int(r["probability"]*10))
        buckets.setdefault(k,[]).append(r)
    report={"status":"EXPERIMENTAL","frozen_forecasts":len(rows),"resolved_binary_events":len(resolved),
            "unadjusted":metrics(resolved),"paired_brier_gap_95pct":brier_gap_ci(resolved),
            "calibration":[{"band":f"{k*10}-{(k+1)*10}%","n":len(rs),
                "mean_forecast":sum(r["probability"] for r in rs)/len(rs),
                "observed_frequency":sum(r["payout"] for r in rs)/len(rs)} for k,rs in sorted(buckets.items())]}
    # Fix a chronological boundary based on all frozen forecasts, including
    # unresolved ones. Train only on outcomes actually available before it.
    ordered=sorted(rows,key=lambda r:(r["observed_at"],r["event_id"]))
    split=int(len(ordered)*.7)
    if split<=0 or split>=len(ordered):
        report["holdout"]={"status":"insufficient_data","minimum_train":MIN_TRAIN,"minimum_test":MIN_TEST}
        return report
    boundary=ordered[split]["observed_at"]
    train=[r for r in resolved if r["observed_at"]<boundary and r.get("verified_at") is not None and r["verified_at"]<boundary]
    test=[r for r in resolved if r["observed_at"]>=boundary]
    h={"minimum_train":MIN_TRAIN,"minimum_test":MIN_TEST,"train":len(train),"test":len(test),"boundary":boundary,
       "status":"insufficient_data"}
    if len(train)>=MIN_TRAIN and len(test)>=MIN_TEST:
        # Fixed five-point grid. Only earlier resolved outcomes choose alpha;
        # no tuning on the test outcomes. Never activates in the trading logic.
        alpha=min((0,.25,.5,.75,1),key=lambda a:metrics(train,a)["brier"])
        h.update(status="research_only",alpha=alpha,metrics=metrics(test,alpha),
                 paired_brier_gap_95pct=brier_gap_ci(test,alpha))
    report["holdout"]=h
    report["note"]="Frozen first forecast per event; top-volume selection bias remains. Chronological holdout is a research diagnostic, not a permanently untouched test; repeated reports must not be used to tune and retest. Negative Brier gap favors model. Correlated event families can still narrow intervals."
    return report
