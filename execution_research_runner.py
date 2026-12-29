"""Finite opt-in public-data runner for isolated v0.14 execution research.

Runs no orders or fills. Strategy gates are reused unchanged from lab.py; all
observations, including rejects, go only to a separate research SQLite file.
"""
from __future__ import annotations

import argparse
import json
import math
import tempfile
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from arb_lab import market_delay, same_market
from execution_research import (ExecutionResearchStore, MODEL_VERSION, STRATEGIES,
                                _book_fingerprint, refresh_quote_after_latency,
                                report_execution_quality)
from lab import make_pick, market_side, trade_budget
from lab_profiles import PROFILES
from paper import Ledger
from research import (PublicData, audit_market, epoch, fee_assumption, market_identity,
                      decimal, validate_book)

DEFAULT_CYCLES = 10
DEFAULT_INTERVAL = 60
DEFAULT_LIMIT = 200
MODELED_LATENCY_SECONDS = 5
RETRY_DELAYS = (1, 2, 4)
MAX_BOOK_AGE = 5
MAX_CONCURRENT_MARKET_REFRESHES = 6


def _same_market(original, original_audit, refreshed, at, latency):
    same_market(original, original_audit, refreshed, at, latency)
    old_fee, _ = fee_assumption(original)
    new_fee, _ = fee_assumption(refreshed)
    if old_fee != new_fee:
        raise ValueError("fee schedule changed")
    return refreshed


def _outcome_pair(prices):
    try:
        values = [float(x) for x in prices]
        if len(values) == 2 and all(math.isfinite(x) and 0 <= x <= 1 for x in values):
            total = sum(values)
            return (values[0] / total, values[1] / total) if total else (None, None)
    except (TypeError, ValueError):
        pass
    return None, None


def _proposal(strategy, market, audit, book, now, virtual_ledger):
    try:
        idx = market_side(market, audit, strategy.lower(), now)
        budget = trade_budget(virtual_ledger)
        pick = make_pick(market, audit, strategy.lower(), idx, book, now, budget)
        baseline_pair = _outcome_pair(market.get("outcomePrices"))
        baseline = baseline_pair[idx] if baseline_pair else None
        side_name = audit["outcomes"][idx]
        if side_name.lower() in ("yes", "true"):
            probability = pick["ev"]["model_prob_conservative"]
        elif side_name.lower() in ("no", "false"):
            probability = 1.0 - pick["ev"]["model_prob_conservative"]
        else:
            # Binary event outcomes are preserved as labels; only YES/NO-like
            # outcomes can be calibrated against the corresponding market baseline.
            probability = None
        return {"ok": True, "pick": pick, "side_index": idx, "side": side_name,
                "probability": probability, "market_baseline": baseline,
                "model_edge": pick["ev"].get("ev_per_dollar"), "rejection_reason": None}
    except Exception as exc:
        return {"ok": False, "pick": None, "rejection_reason": str(exc),
                "probability": None, "market_baseline": None, "model_edge": None}


def _fetch_market_refreshes(markets, refresh_market, workers=MAX_CONCURRENT_MARKET_REFRESHES):
    unique = {}
    for market in markets:
        slug = market.get("slug")
        if slug and slug not in unique:
            unique[slug] = market
    results = {}
    if refresh_market is None:
        return {slug: market for slug, market in unique.items()}
    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(unique) or 1))) as pool:
        futures = {slug: pool.submit(refresh_market, slug) for slug in unique}
        for slug, future in futures.items():
            try:
                results[slug] = future.result()
            except Exception as exc:
                results[slug] = {"_refresh_error": type(exc).__name__}
    return results


def _fetch_books_batched(api, assets, max_attempts=4, backoff=(1, 2, 4), sleep_fn=time.sleep):
    """Bound each request to 50 assets and retry failed batches with bounded backoff."""
    result = {}
    errors = Counter()
    requests = 0
    unique_assets = list(dict.fromkeys(str(a) for a in assets))
    for start in range(0, len(unique_assets), 50):
        batch = unique_assets[start:start + 50]
        missing = list(batch)
        for attempt in range(max_attempts):
            try:
                requests += 1
                response = api.books(missing)
                got = {str(k): v for k, v in response.items()} if isinstance(response, dict) else {}
                result.update(got)
                missing = [asset for asset in missing if asset not in got]
                if not missing:
                    break
                errors["missing_books"] += len(missing)
            except Exception as exc:
                # Rate limiting is tracked distinctly; response bodies/URLs are not logged.
                message = str(exc).lower()
                errors["rate_limited" if "429" in message or "rate limit" in message else type(exc).__name__] += len(missing)
            if attempt < max_attempts - 1:
                sleep_fn(backoff[min(attempt, len(backoff) - 1)])
        if missing:
            errors["exhausted_assets"] += len(missing)
    return result, dict(errors), requests


def scan_cycle(markets, api, store, run_id, virtual_ledgers, *, refresh_market=None,
               clock=time.time, sleep=time.sleep, latency_seconds=MODELED_LATENCY_SECONDS,
               retry_delays=RETRY_DELAYS, max_book_age=MAX_BOOK_AGE):
    """Evaluate one shared market snapshot; retry public books after modeled latency."""
    from threading import Lock
    from research import simulate_buy
    cycle_start=float(clock())
    selected=[]; seen_events=set(); invalid=[]; duplicate=[]
    for market in markets:
        audit=audit_market(market,cycle_start)
        if not audit["pass"]:
            invalid.append((market,audit,"market audit: "+", ".join(audit["issues"])))
            continue
        if audit["event_id"] in seen_events:
            duplicate.append((market,audit,"duplicate underlying event"))
            continue
        seen_events.add(audit["event_id"]); selected.append((market,audit))

    request_lock=Lock(); request_counter=Counter(); api_failures=Counter()
    class CountedAPI:
        def books(self, assets):
            with request_lock: request_counter["book_batches"]+=1
            try:
                return api.books(assets)
            except Exception as exc:
                message=str(exc).lower()
                key="rate_limited" if "429" in message or "rate limit" in message else type(exc).__name__
                with request_lock: api_failures[key]+=1
                raise
    counted_api=CountedAPI()

    initial_assets=[asset for _,audit in selected for asset in audit["asset_ids"]]
    initial_books,initial_errors,initial_count=_fetch_books_batched(
        counted_api,initial_assets,max_attempts=1,backoff=(),sleep_fn=sleep)
    initial_receipt=float(clock())
    original={}; initial_reasons=Counter(); refresh_errors=Counter(initial_errors)
    markets_need_refresh=[]
    for market,audit in selected:
        slug=market.get("slug"); has_any=False
        for strategy in STRATEGIES:
            virtual=virtual_ledgers[strategy.lower()]
            try:
                idx=market_side(market,audit,strategy.lower(),cycle_start)
                asset=audit["asset_ids"][idx]; raw=initial_books.get(asset)
                if raw is None: raise ValueError("initial public book unavailable")
                source=epoch(raw.get("timestamp"))
                if source is None: raise ValueError("initial quote timestamp missing/invalid")
                if source>initial_receipt+1: raise ValueError("future initial quote timestamp")
                validate_book(raw,asset,audit["condition_id"],initial_receipt,max_age=max_book_age)
                proposal=_proposal(strategy,market,audit,raw,cycle_start,virtual)
                if not proposal["ok"]:
                    reason=proposal["rejection_reason"] or "strategy gate rejected"
                    original[(slug,strategy)]={"ok":False,"reason":reason,"asset":asset}
                    initial_reasons[reason]+=1
                else:
                    original[(slug,strategy)]={**proposal,"asset":asset,"book":raw,
                        "book_fingerprint":_book_fingerprint(raw),"source_timestamp":source,
                        "received_at":initial_receipt}
                    has_any=True
            except Exception as exc:
                reason=str(exc) or type(exc).__name__
                original[(slug,strategy)]={"ok":False,"reason":reason,"asset":None}
                initial_reasons[reason]+=1
        if has_any: markets_need_refresh.append((market,audit))

    # Respect the modeled wait before the first post-signal refresh; subsequent
    # attempts use precisely the helper's bounded 1/2/4-second schedule.
    target=cycle_start+float(latency_seconds)
    sleep(max(0.0,target-float(clock())))
    def refresh_one(market,audit):
        slug=market.get("slug"); assets=audit["asset_ids"]
        source_books={str(a):initial_books[str(a)] for a in assets if str(a) in initial_books}
        if len(source_books)!=len(assets):
            return slug,{"status":"rejected","rejection_reason":"initial paired book missing",
                         "retry_count":0,"failure_kind":"missing_initial_book"}
        try:
            return slug,refresh_quote_after_latency(
                counted_api,assets,audit["condition_id"],signal_at=cycle_start,
                latency_seconds=latency_seconds,now_fn=clock,sleep_fn=sleep,
                max_age=max_book_age,retry_delays=retry_delays,signal_books=source_books)
        except Exception as exc:
            return slug,{"status":"rejected","rejection_reason":"refresh exception: "+type(exc).__name__,
                         "retry_count":0,"failure_kind":"refresh_exception"}

    quotes={}
    with ThreadPoolExecutor(max_workers=max(1,min(MAX_CONCURRENT_MARKET_REFRESHES,len(markets_need_refresh) or 1))) as pool:
        futures=[pool.submit(refresh_one,m,a) for m,a in markets_need_refresh]
        for future in futures:
            try:
                slug,result=future.result(); quotes[slug]=result
                if result.get("status")=="rejected": refresh_errors[result.get("failure_kind","refresh_rejected")]+=1
            except Exception as exc:
                refresh_errors[type(exc).__name__]+=1

    refresh_market_rows=_fetch_market_refreshes([m for m,a in markets_need_refresh],refresh_market)
    decisions=Counter(); rejection_reasons=Counter(); latencies=[]; ages=[]; slips=[]
    recovered=0; original_rejected=sum(initial_reasons.values())
    adjusted_rejected=0; total_slots=len(markets)*len(STRATEGIES)
    for _,_,reason in invalid+duplicate:
        key = "duplicate_underlying_event" if reason == "duplicate underlying event" else reason
        rejection_reasons[key]+=len(STRATEGIES)
        original_rejected+=len(STRATEGIES)
        adjusted_rejected+=len(STRATEGIES)

    def rejected_record(event_id,market_id,ts,reason):
        nonlocal adjusted_rejected
        signals={s:{"timestamp":ts,"decision":"REJECT","original_decision":"REJECT",
                    "rejection_reason":reason,"retry_count":0} for s in STRATEGIES}
        store.record_comparisons(run_id,event_id,market_id,ts,signals)
        decisions["REJECT"]+=len(STRATEGIES)

    recorded_reject_keys=set()
    for market,audit,reason in invalid+duplicate:
        slug=str(market.get("slug") or market.get("conditionId") or "unknown")
        # One audit row set per rejected market/reason/run; repeated feed copies
        # remain counted in rejection diagnostics but do not duplicate observations.
        event_key=f"rejected:{slug}:{reason}"
        if event_key in recorded_reject_keys:
            continue
        recorded_reject_keys.add(event_key)
        rejected_record(event_key,slug,cycle_start,reason)

    for market,audit in selected:
        slug=market.get("slug"); event_id=audit["event_id"]
        quote=quotes.get(slug,{"status":"rejected","rejection_reason":"refresh quote unavailable","retry_count":0})
        refreshed_market=refresh_market_rows.get(slug)
        if isinstance(refreshed_market,dict) and refreshed_market.get("_refresh_error"): refreshed_market=None
        signal_set={}
        for strategy in STRATEGIES:
            base=original.get((slug,strategy),{"ok":False,"reason":"original decision unavailable","asset":None})
            original_decision="ALLOW" if base.get("ok") else "REJECT"
            decision=original_decision; reason=base.get("reason")
            refreshed=quote.get("books",{}).get(str(base.get("asset"))) if base.get("asset") else None
            pick=base.get("pick") if base.get("ok") else None
            probability=base.get("probability"); market_baseline=base.get("market_baseline")
            retry_count=int(quote.get("retry_count",0)); source_ts=quote.get("source_timestamp")
            receipt=quote.get("receipt_timestamp"); net_latency=quote.get("network_latency_seconds")
            quote_age=quote.get("quote_age_seconds"); unchanged=bool(quote.get("unchanged_snapshot")); slippage=None
            if decision=="ALLOW":
                try:
                    if quote.get("status")=="rejected" or refreshed is None:
                        raise ValueError(quote.get("rejection_reason") or "fresh retry quote missing")
                    raw=refreshed["raw"]
                    if refreshed_market is None: raise ValueError("market refresh failed")
                    from arb_lab import same_market
                    delay=max(float(latency_seconds),market_delay(refreshed_market))
                    same_market(market,audit,refreshed_market,receipt,delay)
                    check_audit=audit_market(refreshed_market,receipt)
                    if check_audit["asset_ids"][base["side_index"]]!=base["asset"]:
                        raise ValueError("asset identity changed")
                    proposal=_proposal(strategy,refreshed_market,check_audit,raw,receipt,virtual_ledgers[strategy.lower()])
                    if not proposal["ok"]: raise ValueError(proposal["rejection_reason"])
                    if proposal["side_index"] != base["side_index"]:
                        raise ValueError("strategy side changed during quote refresh")
                    pick=proposal["pick"]
                    probability=proposal.get("probability"); market_baseline=proposal.get("market_baseline")
                    fee_model,_=fee_assumption(refreshed_market)
                    from research import simulate_buy
                    from decimal import Decimal as DecimalType
                    fill=simulate_buy(raw,pick["stake"],fee_model,
                        min(decimal(pick["entry_price"])+DecimalType(".02"),DecimalType(".97")),
                        refreshed_market.get("orderMinSize") or 0,raw.get("min_order_size") or 0)
                    slippage=(float(fill["average_price"])-float(pick["entry_price"]))*100
                    slips.append(slippage)
                    if quote.get("status")=="recovered": recovered+=1
                    latencies.append(net_latency); ages.append(quote_age); reason=None
                except Exception as exc:
                    decision="REJECT"; reason=str(exc)
            if decision!="ALLOW":
                adjusted_rejected+=1; rejection_reasons[reason or "unspecified"]+=1
            decisions[decision]+=1
            signal_set[strategy]={"timestamp":cycle_start,"decision":decision,
                "original_decision":original_decision,"outcome":base.get("side"),
                "probability":probability,"market_baseline":market_baseline,
                "model_edge":base.get("model_edge"),"net_edge":pick.get("ev",{}).get("ev_per_dollar") if pick else None,
                "rejection_reason":reason,"quote_source_timestamp":source_ts,
                "quote_receipt_timestamp":receipt,"network_latency_seconds":net_latency,
                "quote_age_seconds":quote_age,"retry_count":retry_count,"unchanged_book":unchanged,
                "shares":pick.get("shares") if pick else None,"cost":None,"fees":None,
                "slippage":None,"slippage_points":slippage,"paper_only_no_fill":True}
        store.record_comparisons(run_id,event_id,slug or audit["condition_id"],cycle_start,signal_set)

    # CountedPublicAPI sees exact individual public book-batch calls.
    request_count=request_counter.get("book_batches", 0)+len(refresh_market_rows)
    # Merge API errors from initial and refresh fetches with deterministic counts.
    errors=Counter(initial_errors); errors.update(refresh_errors); errors.update(api_failures)
    return {"cycle_started_at":cycle_start,"markets_received":len(markets),
        "markets_selected":len(selected),"candidate_decisions":total_slots,
        "decision_counts":dict(decisions),"original_rejected":original_rejected,
        "original_rejection_rate":original_rejected/total_slots if total_slots else None,
        "retry_adjusted_rejected":adjusted_rejected,
        "retry_adjusted_rejection_rate":adjusted_rejected/total_slots if total_slots else None,
        "recovered_opportunities":recovered,"api_errors":dict(errors),
        "rejection_reasons":dict(rejection_reasons),
        "mean_quote_age_seconds":sum(ages)/len(ages) if ages else None,
        "mean_network_latency_seconds":sum(latencies)/len(latencies) if latencies else None,
        "mean_slippage_points":sum(slips)/len(slips) if slips else None,
        "api_requests":request_count,"lookahead_rejections":sum("future" in k.lower() for k in rejection_reasons),
        "mode":"PAPER_SHADOW_NO_FILLS"}


def aggregate_api_errors(cycle_results):
    """Sum per-cycle API error counters deterministically."""
    totals=Counter()
    for cycle in cycle_results:
        errors=cycle.get("api_errors",{}) if isinstance(cycle,dict) else {}
        if isinstance(errors,dict):
            for key,value in errors.items():
                totals[str(key)]+=int(value)
    return dict(totals)


def run_cycles(*, market_fetcher, api, store, cycles=10, interval_seconds=60,
               market_limit=200, refresh_market=None, clock=time.time, sleep=time.sleep,
               latency_seconds=MODELED_LATENCY_SECONDS):
    """Execute exactly `cycles` finite market scans and persist to isolated store."""
    if cycles != 10:
        raise ValueError("v0.14.1 smoke runner executes exactly 10 cycles")
    if not 1 <= market_limit <= 200 or interval_seconds != 60:
        raise ValueError("v0.14.1 scan must use <=200 markets and 60-second cadence")
    from lab import trade_budget
    from paper import Ledger
    virtuals={}
    for strategy in STRATEGIES:
        ledger=Ledger(":memory:"); ledger.init_account(500); virtuals[strategy.lower()]=ledger
    run_ids=[]; cycles_out=[]; start_clock=float(clock())
    try:
        for index in range(cycles):
            cycle_start=float(clock())
            run_id=store.create_run({"cycle":index+1,"interval_seconds":interval_seconds,
                                     "market_limit":market_limit,"strategies":list(STRATEGIES),
                                     "mode":"paper shadow only"},started_at=cycle_start)
            run_ids.append(run_id)
            try:
                markets=market_fetcher(market_limit)
                # Use current in-memory account snapshots only for sizing; no fills
                # are booked in these disposable ledgers.
                cycle_result=scan_cycle(markets,api,store,run_id,virtuals,refresh_market=refresh_market,
                                        clock=clock,sleep=sleep,latency_seconds=latency_seconds)
            except Exception as exc:
                cycle_result={"cycle_started_at":cycle_start,"mode":"PAPER_SHADOW_NO_FILLS",
                              "error":type(exc).__name__,"message":str(exc),"markets_received":0,
                              "candidate_decisions":0,"request_count_estimate":1}
            cycles_out.append(cycle_result)
            if index < cycles-1:
                elapsed=float(clock())-cycle_start
                sleep(max(0.0,interval_seconds-elapsed))
    finally:
        for ledger in virtuals.values(): ledger.db.close()
    quality=report_execution_quality(store)
    return {"mode":"PAPER_SHADOW_NO_FILLS","cycles":len(cycles_out),"cycle_results":cycles_out,
            "api_usage_estimate":sum(x.get("request_count_estimate",0) for x in cycles_out),
            "api_errors":aggregate_api_errors(cycles_out),
            "quality_report":quality,"run_ids":run_ids,
            "note":"No orders or fills. Original strategy gate functions reused as-is; no strategy DBs or study labels accessed."}


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cycles",type=int,default=10)
    parser.add_argument("--interval",type=int,default=60)
    parser.add_argument("--limit",type=int,default=200)
    parser.add_argument("--db",default=None,help="isolated research DB; omitted creates temporary DB")
    parser.add_argument("--latency",type=int,default=MODELED_LATENCY_SECONDS)
    args=parser.parse_args(argv)
    if args.cycles!=10 or args.interval!=60 or not 1<=args.limit<=200:
        parser.error("runner requires 10 cycles, 60-second interval, and 1-200 market limit")
    import tempfile
    from main import fetch, market_by_slug, top_markets
    from research import PublicData
    api=PublicData(fetch)
    if args.db:
        with ExecutionResearchStore(args.db) as store:
            result=run_cycles(market_fetcher=top_markets,api=api,store=store,cycles=args.cycles,
                              interval_seconds=args.interval,market_limit=args.limit,
                              refresh_market=market_by_slug,latency_seconds=args.latency)
    else:
        with tempfile.TemporaryDirectory(prefix="v014-execution-") as temp:
            with ExecutionResearchStore(Path(temp)/"execution-research.sqlite3") as store:
                result=run_cycles(market_fetcher=top_markets,api=api,store=store,cycles=args.cycles,
                                  interval_seconds=args.interval,market_limit=args.limit,
                                  refresh_market=market_by_slug,latency_seconds=args.latency)
    print(json.dumps(result,sort_keys=True,default=str))
    return 0


if __name__=="__main__":
    raise SystemExit(main())
