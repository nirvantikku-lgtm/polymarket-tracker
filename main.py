#!/usr/bin/env python3
"""Polymarket Tracker v0.10 - live, read-only. No trading, not financial advice."""
import argparse, csv, io, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from decimal import Decimal, ROUND_DOWN
from execution.metadata import execution_market
from execution.quotes import execution_quote
from paper import Ledger, DEFAULT_DB
from research import PublicData, audit_market, epoch, wallet_exposure, validate_book, book_features

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"
DISCLAIMER = "Signals are simple heuristics, NOT financial advice. No guaranteed profits."
PICK_DISCLAIMER = ("NOT financial advice. This is a transparent heuristic experiment, not an edge. "
                   "You may lose your entire stake. Prices already reflect public information; "
                   "check legality/age rules, live ask price, fees and slippage before any trade. No auto-trading.")

def fetch(url, headers=None, data=None, method=None, *, timeout=25):
    h = {"User-Agent": "polymarket-tracker/0.4"}
    if headers: h.update(headers)
    req = urllib.request.Request(url, headers=h, data=data, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

def top_markets(limit=10):
    if not 1<=limit<=1000: raise ValueError("market limit must be 1 to 1000")
    rows=[]; seen=set(); offset=0
    while offset<limit and len(rows)<limit:
        page_size=min(100,limit-offset)
        q=urllib.parse.urlencode({"active":"true","closed":"false","order":"volume24hr","ascending":"false","limit":page_size,"offset":offset})
        page=fetch(f"{GAMMA}/markets?{q}")
        if not isinstance(page,list): raise ValueError("unexpected market list response")
        for m in page:
            k=m.get("conditionId") or m.get("slug")
            if k and k not in seen: rows.append(m); seen.add(k)
        offset+=len(page)
        if len(page)<page_size: break
    return rows[:limit]

def leaderboard(limit=10, period="month", sort_by="PNL", category="overall"):
    q = urllib.parse.urlencode({"time_period":period,"sort_by":sort_by,"category":category,"limit":limit})
    d = fetch(f"{DATA}/v2/leaderboard?{q}")
    return d.get("data", d) if isinstance(d, dict) else d

def search_markets(query, limit=10):
    q = urllib.parse.urlencode({"q":query,"limit_per_type":limit})
    return fetch(f"{GAMMA}/public-search?{q}")

def recent_trades(limit=50, min_usd=0):
    """Whale filter: notional = size*price."""
    d = fetch(f"{DATA}/v2/trades?limit={max(limit,100)}")
    rows = d.get("data", d) if isinstance(d, dict) else d
    for r in rows: r["notional_usd"] = float(r.get("size") or 0) * float(r.get("price") or 0)
    return [r for r in rows if r["notional_usd"] >= min_usd][:limit]

def fmt_money(v):
    try: return f"${float(v):,.0f}"
    except (TypeError, ValueError): return str(v)

def parse_prices(m):
    raw = m.get("outcomePrices") or "[]"
    try: return json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError: return []

def yes_price(m):
    p = parse_prices(m)
    try: return float(p[0])
    except (IndexError, TypeError, ValueError): return None

def signals(m):
    """Heuristic edge flags. Educational only."""
    out, y = [], yes_price(m)
    vol, liq = float(m.get("volume24hr") or 0), float(m.get("liquidityNum") or m.get("liquidity") or 0)
    spread = float(m.get("spread") or 0)
    ch1h = m.get("oneHourPriceChange")
    if ch1h is not None and abs(float(ch1h)) >= 0.05:
        out.append(f"momentum 1h {float(ch1h)*100:+.1f}pts")
    if vol > 0 and liq > 0 and vol/liq >= 2:
        out.append(f"hot volume/liquidity {vol/liq:.1f}x")
    if spread and spread <= 0.01 and liq >= 100_000:
        out.append("tight spread + deep liquidity (efficient, hard edge)")
    if spread >= 0.05:
        out.append(f"wide spread {spread:.2f} (costly to trade, possible stale price)")
    if y is not None and (y <= 0.05 or y >= 0.95) and vol >= 500_000:
        out.append("extreme price + high volume (tail risk / late info?)")
    return out

def parse_outcomes(m):
    raw = m.get("outcomes") or '["Yes","No"]'
    try:
        out = json.loads(raw) if isinstance(raw, str) else raw
        return out if isinstance(out, list) and out else ["Yes", "No"]
    except json.JSONDecodeError:
        return ["Yes", "No"]

def parse_dt(v):
    if not v: return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return dt if dt.tzinfo else None
    except ValueError: return None

def is_stale(m, now=None):
    """Stale = inactive/closed/archived, not updated in 6h, or thin volume/liquidity.
    Live sports markets can have a past endDate (=start), so a recently-updated
    active market is not rejected on endDate alone."""
    now = now or datetime.now(timezone.utc)
    if m.get("closed") or m.get("archived") or m.get("active") is False: return True
    upd = parse_dt(m.get("updatedAt"))
    if upd and (now - upd).total_seconds() > 6 * 3600: return True
    end = parse_dt(m.get("endDate"))
    if end and (now - end).total_seconds() > 24 * 3600 and not (upd and (now - upd).total_seconds() <= 3600):
        return True
    if float(m.get("volume24hr") or 0) < 10_000: return True
    if float(m.get("liquidityNum") or m.get("liquidity") or 0) < 10_000: return True
    return False

def score_market(m, trades=None, now=None):
    """Transparent 0-100 heuristic score, or None if filtered out.
    momentum 30 + volume/liquidity 25 + spread 20 + liquidity depth 15 + whale flow 10.
    Side follows 1h momentum direction (Yes if up/flat, else No)."""
    y = yes_price(m)
    if y is None or y < 0.05 or y > 0.95 or is_stale(m, now): return None
    prices = parse_prices(m)
    try: no = float(prices[1])
    except (IndexError, TypeError, ValueError): no = 1 - y
    if no < 0.05 or no > 0.95: return None
    ch = float(m.get("oneHourPriceChange") or 0)
    side_idx = 0 if ch >= 0 else 1
    outcomes = parse_outcomes(m)
    side = str(outcomes[side_idx]) if side_idx < len(outcomes) else ("Yes" if side_idx == 0 else "No")
    entry = y if side_idx == 0 else no
    vol = float(m.get("volume24hr") or 0)
    liq = float(m.get("liquidityNum") or m.get("liquidity") or 0)
    spread = m.get("spread"); spread = float(spread) if spread is not None else None
    reasons, comp = [], {}
    comp["momentum"] = round(30 * min(abs(ch) / 0.10, 1.0), 1)
    reasons.append(f"momentum 1h {ch*100:+.1f}pts -> follow {side} ({comp['momentum']}/30)"
                   + ("; WARNING large move, chasing risk" if abs(ch) >= 0.20 else ""))
    ratio = vol / liq if liq > 0 else 0
    comp["volume_liquidity"] = round(25 * min(ratio / 5.0, 1.0), 1)
    reasons.append(f"volume/liquidity {ratio:.1f}x, vol24h {fmt_money(vol)} ({comp['volume_liquidity']}/25)")
    comp["spread"] = round(20 * max(0.0, 1 - max(0.0, (spread or 0.05) - 0.01) / 0.09), 1) if spread is not None else 5.0
    reasons.append(f"spread {spread if spread is not None else 'unknown'} ({comp['spread']}/20)")
    comp["liquidity"] = round(15 * min(liq / 500_000, 1.0), 1)
    reasons.append(f"liquidity {fmt_money(liq)} ({comp['liquidity']}/15)")
    # Whale flow: net recent large-trade notional aligned with side (outcome_index).
    net, matched = 0.0, 0
    for t in trades or []:
        if not ((m.get("conditionId") and t.get("condition_id")==m.get("conditionId")) or
                (m.get("slug") and t.get("slug")==m.get("slug"))): continue
        if t.get("outcome_index") not in (0,1) or str(t.get("side","")).upper() not in ("BUY","SELL"): continue
        matched += 1
        aligned = (t.get("outcome_index") == side_idx)
        sign = 1 if str(t.get("side", "")).upper() == "BUY" else -1
        if not aligned: sign = -sign
        net += sign * float(t.get("notional_usd") or float(t.get("size") or 0) * float(t.get("price") or 0))
    comp["whale_flow"] = round(10 * min(max(net, 0) / 5000, 1.0), 1) if matched else 0.0
    reasons.append(f"whale flow net {fmt_money(net)} aligned from {matched} recent large trade(s) ({comp['whale_flow']}/10)"
                   if matched else "whale flow: no matching recent large trades (0/10)")
    return {"question": m.get("question"), "slug": m.get("slug"), "side": side, "side_index": side_idx,
            "entry_price": round(entry, 4), "yes_price": round(y, 4), "score": round(sum(comp.values()), 1),
            "components": comp, "reasons": reasons, "volume24hr": vol, "liquidity": liq,
            "spread": spread, "change_1h": ch, "end_date": m.get("endDate"),
            "has_rules": bool(m.get("description") or ((m.get("events") or [{}])[0].get("description") if m.get("events") else None)),
            "resolution_source": ((m.get("events") or [{}])[0].get("resolutionSource") if m.get("events") else m.get("resolutionSource"))}

def pick_candidate(markets, trades=None, bankroll=100.0, now=None):
    """ONE highest-scoring candidate, or None. Stake capped at 2% of bankroll,
    scaled by score (suggested % = 2% x score/100)."""
    if not math.isfinite(bankroll) or bankroll <= 0: raise ValueError("bankroll must be finite and > 0")
    scored = [s for s in (score_market(m, trades, now) for m in markets) if s]
    if not scored: return None
    best = max(scored, key=lambda s: s["score"])
    return size_candidate(best,bankroll,len(markets),len(scored))


def size_candidate(best,bankroll,scanned,eligible):
    best=dict(best)
    pct = round(2.0 * best["score"] / 100, 2)  # % of bankroll, hard cap 2%
    stake = float((Decimal(str(bankroll))*Decimal(str(pct))/100).quantize(Decimal(".01"),rounding=ROUND_DOWN))
    entry = best["entry_price"]
    best["ev"] = ev_gates(best)
    if best["ev"]["decision"] == "NO_TRADE": pct, stake = 0.0, 0.0
    best.update({"bankroll": bankroll, "stake_pct": pct, "max_stake_pct": 2.0,
                 "max_stake": float((Decimal(str(bankroll))*Decimal(".02")).quantize(Decimal(".01"),rounding=ROUND_DOWN)), "stake": stake,
                 "shares": round(stake / entry, 2) if entry else 0,
                 "take_profit_price": round(min(entry + 0.10, 0.95), 4),
                 "stop_price": round(max(entry - 0.07, 0.02), 4),
                 "candidates_scanned": scanned, "candidates_eligible": eligible,
                 "disclaimer": PICK_DISCLAIMER})
    return best

def format_pick(p):
    if not p:
        return ("No eligible candidate right now (all filtered: extreme price <5%/>95%, "
                "stale, or thin volume/liquidity). No trade is a valid pick.\n" + PICK_DISCLAIMER)
    ev = p.get("ev", {})
    if ev.get("decision") == "NO_TRADE":
        return "\n".join([f"NO TRADE - best candidate failed gates: {', '.join(ev.get('failed_gates',[]))}",
            f"Best candidate was: {p['side']} @ {p['entry_price']:.2f} - {p['question']} (score {p['score']}/100)",
            f"Uncalibrated heuristic prob {ev.get('model_prob_conservative')} vs entry {p['entry_price']} = EV {ev.get('ev_per_dollar',0)*100:+.1f}% per $ after assumed buffers",
            "Gates: " + ", ".join(f"{k}={'PASS' if v else 'FAIL'}" for k,v in ev.get("gates",{}).items()),
            "No signal is a valid signal. Log it with: python3 main.py paper log", PICK_DISCLAIMER])
    lines = [f"PICK (heuristic only, gates passed): {p['side']} @ {p['entry_price']:.2f}  -  {p['question']}",
             f"Score {p['score']}/100  components: " + ", ".join(f"{k} {v}" for k, v in p["components"].items()),
             f"Stake: ${p['stake']:.2f} = {p['stake_pct']}% of ${p['bankroll']:.2f} bankroll "
             f"(hard cap 2% = ${p['max_stake']:.2f})  ~{p['shares']} shares",
             f"Entry: only at <= {min(p['entry_price'] + 0.02, 0.97):.2f} live ask; do not chase above that.",
             f"Exit: take profit at {p['take_profit_price']:.2f} (+10pts) or stop at {p['stop_price']:.2f} (-7pts), "
             "whichever first; re-evaluate within 1h, exit if momentum reverses >=5pts against you or spread >0.05.",
             f"Uncalibrated heuristic prob {ev.get('model_prob_conservative')} vs entry {p['entry_price']} = EV {ev.get('ev_per_dollar',0)*100:+.1f}% per $ after assumed buffers; legacy gates PASS (not execution approval)",
             "Reasons:"] + [f"  - {r}" for r in p["reasons"]] + \
            [f"Scanned {p['candidates_scanned']} markets, {p['candidates_eligible']} eligible.", PICK_DISCLAIMER]
    return "\n".join(lines)

# --- v0.3: measurement first, conservative gates, arb/liquidity/lanes/paper ---
import math
from collections import Counter, defaultdict

def _f(v, default=0.0):
    try: return float(v)
    except (TypeError, ValueError): return default

def top_events(limit=50):
    q = urllib.parse.urlencode({"active":"true","closed":"false","order":"volume24hr","ascending":"false","limit":limit})
    return fetch(f"{GAMMA}/events?{q}")

def direct_market_by_slug(slug):
    return fetch(f"{GAMMA}/markets/slug/{urllib.parse.quote(slug, safe='')}", timeout=3)


def market_by_slug(slug):
    q = urllib.parse.urlencode({"slug": slug})
    d = fetch(f"{GAMMA}/markets?{q}")
    return d[0] if isinstance(d, list) and d else None

def microstructure(m):
    """Deterministic microstructure features (no model, just measurement)."""
    y = yes_price(m); bid, ask = m.get("bestBid"), m.get("bestAsk")
    bid = _f(bid, None) if bid is not None else None
    ask = _f(ask, None) if ask is not None else None
    spread = _f(m.get("spread"), (ask-bid) if bid is not None and ask is not None else 0)
    liq = _f(m.get("liquidityNum") or m.get("liquidity")); vol = _f(m.get("volume24hr"))
    upd = parse_dt(m.get("updatedAt"))
    age_min = round((datetime.now(timezone.utc)-upd).total_seconds()/60, 1) if upd else None
    return {"mid": round((bid+ask)/2,4) if bid is not None and ask is not None else y,
            "best_bid": bid, "best_ask": ask, "spread": round(spread,4),
            "spread_bps_of_price": round(spread/y*10000) if y else None,
            "liquidity": liq, "volume24hr": vol,
            "volume_liquidity_ratio": round(vol/liq,3) if liq else None,
            "competitive": m.get("competitive"), "updated_age_min": age_min,
            "last_trade_price": m.get("lastTradePrice"),
            "neglected_score": neglected_score(m)}

def neglected_score(m):
    """frostikk idea: coverage of neglected markets. High = liquid but ignored:
    decent liquidity, low turnover, wide-ish spread, stale updates. 0-100."""
    liq = _f(m.get("liquidityNum") or m.get("liquidity")); vol = _f(m.get("volume24hr"))
    spread = _f(m.get("spread"))
    liq_pts = 35*min(math.log10(liq+1)/6, 1) if liq else 0          # $1M liq -> full
    turnover = vol/liq if liq else 99
    quiet_pts = 35*max(0.0, 1-min(turnover,3)/3)                      # vol<<liq -> quiet
    spread_pts = 20*min(spread/0.05, 1) if spread else 0             # wide = possibly stale
    upd = parse_dt(m.get("updatedAt"))
    age_h = (datetime.now(timezone.utc)-upd).total_seconds()/3600 if upd else 0
    stale_pts = 10*min(age_h/6, 1)
    return round(liq_pts+quiet_pts+spread_pts+stale_pts, 1)

def liquidity_scan(markets, min_liquidity=10000):
    rows = []
    for m in markets:
        ms = microstructure(m)
        if ms["liquidity"] < min_liquidity or yes_price(m) is None: continue
        rows.append({"question": m.get("question"), "slug": m.get("slug"),
                     "yes_pct": round(yes_price(m)*100,2), **ms,
                     "change_1h": m.get("oneHourPriceChange"), "end_date": m.get("endDate")})
    return sorted(rows, key=lambda r: -r["neglected_score"])

def arb_scan(events, min_edge=0.005, fee_buffer=0.01):
    """pm_decoded idea: negRisk multi-outcome groups. Buy-all-Yes arb if
    sum(bestAsk) < 1; sell-all if sum(bestBid) > 1. Edges shown gross and
    after a fee/slippage buffer. Leg risk + incomplete outcome sets can
    erase this; augmented negRisk ('Other' may appear) is flagged."""
    out = []
    for e in events:
        ms = [m for m in e.get("markets",[]) if m.get("negRisk") and not m.get("closed")]
        if len(ms) < 3: continue
        legs, sum_ask, sum_bid, ok = [], 0.0, 0.0, True
        for m in ms:
            y = yes_price(m)
            if y is None or m.get("bestAsk") is None or m.get("bestBid") is None:
                ok = False; ask = bid = 0.0  # incomplete book: mid-price fallback would fake an arb
            else:
                ask, bid = _f(m.get("bestAsk")), _f(m.get("bestBid"))
            sum_ask += ask; sum_bid += bid
            legs.append({"outcome": m.get("groupItemTitle") or m.get("question"),
                         "yes": y, "best_bid": m.get("bestBid"), "best_ask": m.get("bestAsk"),
                         "liquidity": _f(m.get("liquidityNum") or m.get("liquidity"))})
        if not ok: continue
        buy_edge, sell_edge = 1-sum_ask, sum_bid-1
        best = max(buy_edge, sell_edge)
        if best < min_edge: continue
        out.append({"event": e.get("title"), "slug": e.get("slug"), "legs": legs,
                    "n_legs": len(legs), "sum_ask": round(sum_ask,4), "sum_bid": round(sum_bid,4),
                    "buy_all_edge": round(buy_edge,4), "sell_all_edge": round(sell_edge,4),
                    "edge_after_buffer": round(best-fee_buffer,4),
                    "direction": "buy_all_yes" if buy_edge >= sell_edge else "sell_all_yes",
                    "min_leg_liquidity": min(l["liquidity"] for l in legs),
                    "neg_risk_augmented": bool(e.get("negRiskAugmented")),
                    "warning": "gross edge only; leg/execution risk, fees, slippage and possibly incomplete outcome set can erase it"})
    return sorted(out, key=lambda r: -r["edge_after_buffer"])

CATEGORY_KEYWORDS = [
    ("sports", ["nfl","nba","mlb","nhl","soccer","premier league","champions league","win on","vs.","spread:","o/u","ufc","tennis","golf","f1","grand prix","world cup","super bowl","playoffs"]),
    ("politics", ["election","president","senate","congress","governor","nominee","trump","biden","vote","poll","prime minister","parliament"]),
    ("crypto", ["bitcoin","ethereum","btc","eth","solana","crypto","token","xrp","doge"]),
    ("economy", ["fed ","fomc","interest rate","inflation","cpi","gdp","recession","unemployment","tariff","jobs report"]),
    ("tech_ai", ["openai","chatgpt","google","apple","tesla","nvidia","ai model","gpt","iphone","spacex"]),
    ("weather", ["temperature","hurricane","rain","snow","weather","heat"]),
    ("culture", ["oscar","grammy","movie","album","song","celebrity","tiktok","youtube"]),
]
def classify_category(text):
    t = (text or "").lower()
    for cat, kws in CATEGORY_KEYWORDS:
        if any(k in t for k in kws): return cat
    return "other"

def wallet_trades(wallet, limit=500):
    d = fetch(f"{DATA}/v2/trades?limit={limit}&user={urllib.parse.quote(wallet)}")
    rows = d.get("data", d) if isinstance(d, dict) else d
    for r in rows: r["notional_usd"] = _f(r.get("size"))*_f(r.get("price"))
    return rows

def lane_stats(trades, min_usd=5000, max_price=0.85, delay_minutes=5, adverse_pts_per_min=0.002):
    """zettelkasten lane copier, paper only: category stats + copy-eligible
    filter (>=min_usd, price<=max_price, one bet per game/event, BUY only).
    Copy-delay simulator: assumes adverse move of adverse_pts_per_min per
    minute of delay (an assumption to stress-test, not measured fills)."""
    cats = defaultdict(lambda: {"trades":0,"notional":0.0,"buys":0,"price_sum":0.0,"copy_eligible":0})
    seen_games, eligible = set(), []
    for t in sorted(trades, key=lambda x: x.get("timestamp") or 0):
        cat = classify_category((t.get("title") or "")+" "+(t.get("slug") or "")+" "+(t.get("event_slug") or ""))
        c = cats[cat]; c["trades"] += 1; c["notional"] += _f(t.get("notional_usd"))
        c["buys"] += 1 if str(t.get("side","")).upper()=="BUY" else 0
        c["price_sum"] += _f(t.get("price"))
        game = t.get("event_slug") or t.get("slug") or t.get("title")
        if (str(t.get("side","")).upper()=="BUY" and _f(t.get("notional_usd"))>=min_usd
                and _f(t.get("price"))<=max_price and game not in seen_games):
            seen_games.add(game); c["copy_eligible"] += 1
            copy_price = min(_f(t.get("price")) + adverse_pts_per_min*delay_minutes, 0.99)
            eligible.append({"category":cat,"title":t.get("title"),"outcome":t.get("outcome"),
                "price":t.get("price"),"notional_usd":round(_f(t.get("notional_usd")),2),
                "sim_copy_price_after_delay":round(copy_price,4),
                "sim_edge_decay_pts":round((copy_price-_f(t.get("price")))*100,2),
                "wallet":t.get("proxy_wallet"),"name":t.get("name") or t.get("pseudonym")})
    summary = [{"category":k,"trades":v["trades"],"notional":round(v["notional"],2),
                "buy_pct":round(100*v["buys"]/v["trades"],1) if v["trades"] else 0,
                "avg_price":round(v["price_sum"]/v["trades"],3) if v["trades"] else None,
                "copy_eligible":v["copy_eligible"]} for k,v in cats.items()]
    return {"categories":sorted(summary,key=lambda r:-r["notional"]),
            "copy_eligible_trades":eligible,
            "filters":{"min_usd":min_usd,"max_price":max_price,"one_per_game":True,"buys_only":True},
            "delay_simulation":{"delay_minutes":delay_minutes,"adverse_pts_per_min":adverse_pts_per_min,
                "note":"assumed adverse drift, not measured fills; real copy fills are usually worse"},
            "note":"Paper only. Category PnL is NOT shown: trade history alone does not prove a lane is profitable (need resolved positions). Selection bias warning: picking the best wallet/category after the fact inflates backtests."}

def ev_gates(p):
    """pick v2: conservative model prob + EV + deterministic gates/rules audit.
    Model edge = 50% shrinkage of momentum + whale alignment, minus half-spread
    and 1pt cost buffer. Gates must ALL pass or output is NO TRADE."""
    entry, ch = p["entry_price"], p.get("change_1h") or 0
    whale_pts = 0.02*(p["components"].get("whale_flow",0)/10)
    raw_edge = abs(ch)*0.5 + whale_pts
    costs = (p.get("spread") or 0.02)/2 + 0.01
    model = min(max(entry + raw_edge - costs, 0.01), 0.99)
    ev_per_dollar = model/entry - 1 if entry else -1
    gates = {
        "score>=60": p["score"] >= 60,
        "ev>=3pct_after_costs": ev_per_dollar >= 0.03,
        "spread<=0.03": (p.get("spread") is not None and p["spread"] <= 0.03),
        "liquidity>=50000": p.get("liquidity",0) >= 50_000,
        "volume24hr>=100000": p.get("volume24hr",0) >= 100_000,
        "no_chasing_abs_1h_move<=15pts": abs(ch) <= 0.15,
        "entry_10_to_85c": 0.10 <= entry <= 0.85,
        "rules_fields_present": bool(p.get("has_rules")),
    }
    return {"model_prob_conservative":round(model,4),"raw_edge_pts":round(raw_edge*100,2),
            "cost_buffer_pts":round(costs*100,2),"ev_per_dollar":round(ev_per_dollar,4),
            "gates":gates,"failed_gates":[k for k,v in gates.items() if not v],
            "decision":"TRADE_CANDIDATE" if all(gates.values()) else "NO_TRADE"}

# --- paper trading log (measurement/logging first) ---
PAPER_DEFAULT = "paper_log.jsonl"
def paper_log(pick, path=PAPER_DEFAULT, now=None):
    rec = {"logged_at":(now or datetime.now(timezone.utc)).isoformat(),
           "decision":(pick or {}).get("ev",{}).get("decision","NO_TRADE") if pick else "NO_TRADE",
           "pick":pick}
    with open(path,"a") as f: f.write(json.dumps(rec)+"\n")
    return rec

def paper_read(path=PAPER_DEFAULT):
    p = Path(path)
    if not p.exists(): return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]

def paper_evaluate(records, fetch_market=market_by_slug):
    """Legacy observation compatibility: never infer resolution from prices."""
    rows = []
    for r in records:
        pk = r.get("pick") or {}
        row = {"logged_at": r.get("logged_at"), "decision": r.get("decision"),
               "status": "legacy_observation", "slug": pk.get("slug")}
        if pk and r.get("decision") == "TRADE_CANDIDATE":
            try:
                market = fetch_market(pk["slug"])
                cur = float(parse_prices(market)[pk["side_index"]])
                row["indicative_price"] = cur
                row["indicative_markout_pts"] = (cur-pk["entry_price"])*100
            except (Exception):
                pass
        rows.append(row)
    return {"rows":rows,"calibration":[],"note":"Historical observations are not verified fills or settlements."}


def coverage_report(markets, now):
    audits = [audit_market(m,now) for m in markets]
    return {"scanned":len(audits),"passed":sum(a["pass"] for a in audits),
            "issues":dict(Counter(i for a in audits for i in a["issues"])),
            "markets":audits,"note":"Top-volume sample only; missing markets are not measured. Field audit is not legal or semantic rules verification."}


PAPER_MULTI_STRATEGY="v0.5-multi-event-uncalibrated"
BOOK_SHADOW_STRATEGY="v0.5-book-microprice-shadow"


def fresh_trade_sample(trades, now, max_age=300):
    """Only recent nonfuture, unique prints for the whale feature."""
    from research import trade_key
    out=[]; seen=set()
    for trade in trades:
        ts=epoch(trade.get("timestamp"))
        if ts is None or not 0<=now-ts<=max_age: continue
        key=trade_key(trade)
        if key not in seen:
            seen.add(key); out.append(trade)
    return out


def multi_candidates(markets,trades,bankroll,now,already,max_candidates):
    """All legacy EV gates and data audit first; rank only surviving events."""
    dt=datetime.fromtimestamp(now,timezone.utc)
    audit=coverage_report(markets,now)
    audits={r["slug"]:r for r in audit["markets"]}
    qualified=[]; scores=[]
    for m in markets:
        scored=score_market(m,trades,dt)
        if not scored: continue
        p=size_candidate(scored,bankroll,len(markets),0)
        a=audits[m.get("slug")]
        upd=epoch(m.get("updatedAt"))
        blockers=[]
        if p["ev"]["decision"]!="TRADE_CANDIDATE": blockers.extend(p["ev"]["failed_gates"])
        if not a["pass"]: blockers.extend(a["issues"])
        if upd is None or not 0<=now-upd<=180: blockers.append("metadata older than 3 minutes")
        if a["event_id"] in already: blockers.append("event already simulated")
        scores.append({"pick":p,"event_id":a["event_id"],"metadata_age_seconds":now-upd if upd is not None else None,"blockers":blockers})
        if not blockers: qualified.append((p,m,a["event_id"]))
    ranked=sorted(qualified,key=lambda x:(x[0]["score"],x[0]["ev"]["ev_per_dollar"]),reverse=True)
    selected=[]; seen=set()
    for p,m,event in ranked:
        if event in seen: continue
        p["candidates_eligible"]=len(qualified)
        selected.append((p,m))
        seen.add(event)
        if len(selected)>=max_candidates: break
    return selected,audit,scores,len(qualified)


def capture_book_forecasts(ledger,api,markets,audit,max_events=30):
    """Fresh-book microprice experiment; never promotes a forecast to a trade.
    Market metadata can be old even when its CLOB quote is fresh. The shadow
    track uses only the current validated quote, not stale momentum features."""
    existing=ledger.forecast_events(BOOK_SHADOW_STRATEGY)
    audits={a["slug"]:a for a in audit["markets"]}
    chosen=[]; seen=set(existing)
    for m in markets:
        a=audits.get(m.get("slug"))
        if not a or not a["pass"] or a["event_id"] in seen: continue
        seen.add(a["event_id"]); chosen.append((m,a))
        if len(chosen)>=max_events: break
    if not chosen: return {"requested":0,"validated":0,"added":0,"errors":[]}
    try:
        books=api.books([a["asset_ids"][0] for _,a in chosen])
        at=time.time()
    except Exception as exc:
        return {"requested":len(chosen),"validated":0,"added":0,"errors":[str(exc)]}
    items=[]; errors=[]
    for m,a in chosen:
        asset=a["asset_ids"][0]
        try:
            raw=books[asset]; bids,asks=validate_book(raw,asset,a["condition_id"],at)
            f=book_features(bids,asks)
            if Decimal(f["spread"])>Decimal(".03"): raise ValueError("wide book spread")
            p={"slug":m["slug"],"question":m.get("question"),"side_index":0,"side":a["outcomes"][0],
               "entry_price":float(f["mid"]),"ev":{"model_prob_conservative":float(f["microprice"])},
               "book_features":f,"quote_timestamp":raw["timestamp"],"quote_received_at":at}
            items.append((p,a)); ledger.remember_book({"asset_id":asset,"condition_id":a["condition_id"]},raw,at)
        except Exception as exc:
            errors.append({"slug":m.get("slug"),"reason":str(exc)})
    return {"requested":len(chosen),"validated":len(items),
            "added":ledger.add_forecasts(BOOK_SHADOW_STRATEGY,at,items),"errors":errors}


def execute_paper_cycle(ledger,api,args):
    """Network reads parallelized; writes and capital checks remain transactional."""
    start=time.time()
    ledger.expire_pending(start)
    with ThreadPoolExecutor(max_workers=2) as pool:
        fm=pool.submit(top_markets,args.limit); ft=pool.submit(recent_trades,100,500)
        markets=fm.result()
        try:
            trades=ft.result(); whale_ok=True
        except Exception:
            trades=[]; whale_ok=False
    now=time.time()
    before=len(trades); trades=fresh_trade_sample(trades,now)
    picks,audit,scores,eligible=multi_candidates(markets,trades,args.bankroll,now,
        ledger.previously_filled_events(),args.max_candidates)
    audit_by_slug={a["slug"]:a for a in audit["markets"]}
    # Use volume ordering, NOT signal score, for the first shadow example.
    # Forecasts from rejected signals are retained as a separate no-stake cohort.
    shadow=[]
    for row in sorted(scores,key=lambda r:r["pick"]["volume24hr"],reverse=True):
        p=row["pick"]; a=audit_by_slug.get(p["slug"])
        if a and a["pass"] and row["metadata_age_seconds"] is not None and 0<=row["metadata_age_seconds"]<=180:
            shadow.append((p,a))
    frozen=ledger.add_forecasts(PAPER_MULTI_STRATEGY,now,shadow)
    results=[]; pending=[]
    for pick,market in picks:
        rec,created=ledger.record(pick,now,market,strategy=PAPER_MULTI_STRATEGY,slot_seconds=60)
        results.append({"id":rec["id"],"created":created,"status":rec["status"],"reason":rec["reason"],"question":pick["question"]})
        if created and rec["status"]=="pending":
            try:
                delay=float(market.get("secondsDelay") or 0)
                if not math.isfinite(delay) or not 0<=delay<=60: raise ValueError("unsupported market delay")
                pending.append((len(results)-1,market,rec,max(delay,args.latency_seconds)))
            except Exception as exc:
                rec=ledger.reject(rec["id"],str(exc)); results[-1].update(status=rec["status"],reason=rec["reason"])
    if not picks:
        # Every scan remains persisted separately even if the signal slot deduplicates.
        rec,created=ledger.record(None,now,strategy=PAPER_MULTI_STRATEGY,slot_seconds=60)
        results.append({"id":rec["id"],"created":created,"status":rec["status"],"reason":"no distinct event cleared every gate","question":None})
    def quote(item):
        idx,original,rec,latency=item
        time.sleep(max(0,now+latency-time.time()))
        metadata=results[idx]["metadata_attempts"]=[]
        market=execution_market(original,market_by_slug,direct_market_by_slug,
                                ledger.limits.max_data_age_seconds,metadata,time.time)
        trace=results[idx]["quote_attempts"]=[]
        book,received=execution_quote(api,rec,market,latency,trace,time.time,time.sleep)
        return market,book,received
    with ThreadPoolExecutor(max_workers=min(4,max(1,len(pending)))) as pool:
        futures=[pool.submit(quote,item) for item in pending]
        for item,future in zip(pending,futures):
            idx,original,rec,latency=item
            try:
                market,book,at=future.result()
                rec=ledger.fill(rec["id"],market,book,at,latency,args.fee_bps)
            except Exception as exc:
                rec=ledger.reject(rec["id"],f"simulation failed: {exc}")
            results[idx].update(status=rec["status"],reason=rec["reason"],fill=json.loads(rec["fill"]) if rec["fill"] else None)
    # Markout first, then settle. No inferred payouts and no backfill.
    sampling=ledger.sample(api)
    settlement=ledger.settle(api)
    book_shadow=capture_book_forecasts(ledger,api,markets,audit)
    shadow_settlement=ledger.settle_forecasts(api)
    end=time.time()
    summary={"started_at":datetime.fromtimestamp(start,timezone.utc).isoformat(),
        "elapsed_seconds":round(end-start,2),"scanned":len(markets),"audit_pass":audit["passed"],
        "gate_eligible":eligible,"selected":len(picks),"blockers":dict(Counter(b for row in scores for b in row["blockers"])),"fresh_whale_prints":len(trades),
        "raw_whale_prints":before,"whale_source_ok":whale_ok,
        "new_simulated_fills":sum(r["created"] and r["status"]=="filled" for r in results),
        "results":results,"sample":sampling,"settlement":settlement,"new_frozen_forecasts":frozen,"book_shadow":book_shadow,"forecast_settlement":shadow_settlement,
        "available_cash":str(ledger.cash()),"open_cost":str(ledger.open_cost())}
    summary["scan_id"]=ledger.record_scan(start,end,PAPER_MULTI_STRATEGY,"ok",summary,
        {"audit":audit,"scores":scores,"mode":"PAPER_ONLY"})
    return summary


def run_paper_loop(ledger,api,args,clock=time.monotonic,sleep=time.sleep):
    if not 15<=args.interval_seconds<=3600: raise ValueError("--interval-seconds must be 15 to 3600")
    if not 1<=args.max_candidates<=10: raise ValueError("--max-candidates must be 1 to 10")
    if args.cycles is not None and args.cycles<1: raise ValueError("--cycles must be positive")
    ledger.init_account(args.bankroll)
    cycle=0; failures=0
    while args.cycles is None or cycle<args.cycles:
        tick=clock(); start=time.time(); cycle+=1
        try:
            summary=execute_paper_cycle(ledger,api,args); failures=0
        except Exception as exc:
            failures+=1
            summary={"error":str(exc),"consecutive_errors":failures,"mode":"PAPER_ONLY"}
            summary["scan_id"]=ledger.record_scan(start,time.time(),PAPER_MULTI_STRATEGY,"error",summary,{})
        summary["cycle"]=cycle
        print(json.dumps(summary,separators=(",",":")),flush=True)
        if args.cycles is not None and cycle>=args.cycles: break
        # No overlapping cycles, no catch-up bursts. Back off consecutive errors.
        wait=max(0,args.interval_seconds-(clock()-tick))
        if failures: wait=max(wait,min(300,args.interval_seconds*2**min(failures,5)))
        sleep(wait)


def paper_command(args):
    if not math.isfinite(args.latency_seconds) or not 0<=args.latency_seconds<=60:
        raise ValueError("--latency-seconds must be 0 to 60")
    api = PublicData(fetch)
    path = args.db or (str(Path(args.file).with_suffix(".sqlite3")) if args.file!=PAPER_DEFAULT else DEFAULT_DB)
    read_only_actions = {"health","backup","stream-report","replay","report","performance","validate","forecast","list","export"}
    read_only = args.action in read_only_actions
    with Ledger(path, read_only=read_only) as ledger:
        if args.action=="health":
            from operations import health_report
            result=health_report(ledger)
            print(json.dumps(result,indent=2))
            if args.require_fresh and result[args.require_fresh]["status"]!="healthy":
                raise SystemExit(2)
            return
        if args.action=="backup":
            from operations import backup_database
            if not args.out: raise ValueError("paper backup requires --out destination.sqlite3")
            print(json.dumps(backup_database(ledger,args.out),indent=2))
            return
        if args.action in ("study-start","study-report"):
            from study import start_study, study_reports
            result=(start_study(ledger,args.study_strategy,args.study_days,args.study_followup_days,args.study_mode)
                    if args.action=="study-start" else study_reports(ledger,args.study_strategy))
            print(json.dumps(result,indent=2))
            return
        if not read_only:
            migration=ledger.import_legacy(args.file)
            if migration["invalid"]:
                print(f"Skipped {migration['invalid']} invalid legacy records",file=sys.stderr)
            ledger.expire_pending()
        if args.action=="replay":
            from replay import replay_run
            print(json.dumps(replay_run(ledger,args.stream_run,args.replay_latency,args.replay_horizon,args.replay_budget,args.fee_bps),indent=2))
            return
        if args.action=="odds-compare":
            from odds import read_quotes,compare_external
            if not args.odds_file: raise ValueError("odds-compare requires --odds-file with real timestamped quotes")
            print(json.dumps(compare_external(ledger,api,top_markets(args.limit),read_quotes(args.odds_file),args.odds_max_age),indent=2))
            return
        if args.action=="stream":
            from stream import capture, choose_assets
            if not 1<=args.stream_assets<=100: raise ValueError("--stream-assets must be 1 to 100")
            if args.paired and args.stream_assets>50: raise ValueError("paired capture supports up to 50 events")
            assets=choose_assets(top_markets(args.limit),args.stream_assets,time.time(),paired=args.paired)
            result=capture(ledger,assets,args.stream_seconds,args.sample_seconds)
            print(json.dumps(result,indent=2))
            return
        if args.action=="stream-report":
            from stream import evaluate_stream
            print(json.dumps(evaluate_stream(ledger,args.stream_run),indent=2))
            return
        if args.action=="run":
            run_paper_loop(ledger,api,args)
            return
        if args.action=="log":
            ledger.init_account(args.bankroll)
            rows=top_markets(args.limit)
            try:
                trades=recent_trades(100,500)
                whale_source_ok=True
            except Exception:
                trades=[]
                whale_source_ok=False
            now=time.time()
            dt=datetime.fromtimestamp(now,timezone.utc)
            pick=pick_candidate(rows,trades,args.bankroll,dt)
            market=next((m for m in rows if pick and m.get("slug")==pick.get("slug")),None)
            scan=coverage_report(rows,now)
            scan["whale_source_ok"]=whale_source_ok
            scan["scores"]=[dict(scored,ev=ev_gates(scored)) for m in rows
                            if (scored:=score_market(m,trades,dt)) is not None]
            rec,created=ledger.record(pick,now,market,scan=scan)
            if created and rec["status"]=="pending":
                try:
                    delay=float(market.get("secondsDelay") or 0)
                    if not math.isfinite(delay) or not 0<=delay<=60:
                        raise ValueError("unsupported market delay")
                    latency=max(delay,args.latency_seconds)
                    time.sleep(latency)
                    refreshed=execution_market(market,market_by_slug,direct_market_by_slug,
                                               ledger.limits.max_data_age_seconds,[],time.time)
                    book,received=execution_quote(api,rec,refreshed,latency,[],time.time,time.sleep)
                    rec=ledger.fill(rec["id"],refreshed,book,received,latency,args.fee_bps)
                except Exception as exc:
                    rec=ledger.reject(rec["id"],f"simulation failed: {exc}")
            if created:
                with open(args.file,"a") as f:
                    f.write(json.dumps({"signal_id":rec["id"],"logged_at":datetime.fromtimestamp(now,timezone.utc).isoformat(),
                        "decision":rec["decision"],"pick":pick,"status":rec["status"],"mode":"PAPER_ONLY"})+"\n")
            result={"created":created,"database":path,"signal":rec}
            if not args.json:
                print(format_pick(pick))
                print(f"Paper ledger: {rec['status']} ({rec['reason'] or 'recorded'}); no real order placed.")
                if rec["fill"]: print("Simulated fill:",rec["fill"])
                return
        elif args.action=="sample":
            result=ledger.sample(api)
        elif args.action=="settle":
            result=ledger.settle(api)
        elif args.action=="evaluate":
            result={"sampling":ledger.sample(api),"settlement":ledger.settle(api),"report":ledger.report()}
        elif args.action=="export":
            if not args.out: raise ValueError("paper export requires --out FILE.csv")
            ledger.export_csv(args.out)
            result={"exported":args.out}
        elif args.action=="forecast":
            result=ledger.forecast_report()
        elif args.action=="validate":
            result=ledger.validate()
        elif args.action=="list":
            result=ledger.report()["rows"]
        else:
            result=ledger.report()
        if args.json or not isinstance(result,dict):
            print(json.dumps(result,indent=2))
        else:
            print(json.dumps(result,indent=2))


def normalize_markets(rows):
    return [{"question":m.get("question"),"slug":m.get("slug"),"yes_pct":round(yes_price(m)*100,2) if yes_price(m) is not None else None,
             "volume24hr":m.get("volume24hr"),"liquidity":m.get("liquidityNum") or m.get("liquidity"),
             "spread":m.get("spread"),"change_1h":m.get("oneHourPriceChange"),"end_date":m.get("endDate"),
             "signals":"; ".join(signals(m))} for m in rows]

def export(rows, fmt, path=None):
    if fmt == "json": text = json.dumps(rows, indent=2)
    elif fmt == "csv":
        buf = io.StringIO()
        if rows:
            w = csv.DictWriter(buf, fieldnames=list(rows[0].keys())); w.writeheader(); w.writerows(rows)
        text = buf.getvalue()
    else: return None
    if path: Path(path).write_text(text); print(f"Wrote {path}")
    else: print(text)
    return text

def load_config(path="config.json"):
    p = Path(path)
    if not p.exists(): return {"watchlist":[],"interval_seconds":60,"move_threshold_pts":3,"min_whale_usd":5000}
    return {**{"watchlist":[],"interval_seconds":60,"move_threshold_pts":3,"min_whale_usd":5000}, **json.loads(p.read_text())}

def watch(limit=10, interval=60, threshold_pts=3, iterations=None, watchlist=None, sleep=time.sleep):
    """Poll top markets; alert on Yes price moves >= threshold (percentage points)."""
    prev, i = {}, 0
    while iterations is None or i < iterations:
        rows = top_markets(limit)
        if watchlist:
            wl = [w.lower() for w in watchlist]
            rows = [m for m in rows if any(w in (m.get("question","")+" "+m.get("slug","")).lower() for w in wl)] or rows
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S UTC")
        for m in rows:
            y, slug = yes_price(m), m.get("slug") or m.get("question")
            if y is None: continue
            if slug in prev and abs(y-prev[slug])*100 >= threshold_pts:
                print(f"[{ts}] ALERT {m.get('question')} Yes {prev[slug]*100:.1f}% -> {y*100:.1f}% ({(y-prev[slug])*100:+.1f}pts) vol24h {fmt_money(m.get('volume24hr'))}", flush=True)
            prev[slug] = y
        print(f"[{ts}] watching {len(rows)} markets, next poll in {interval}s (Ctrl+C to stop)", flush=True)
        i += 1
        if iterations is None or i < iterations: sleep(interval)
    return prev

def ai_summary(rows):
    """Optional: OPENAI_API_KEY, ANTHROPIC_API_KEY, or GEMINI_API_KEY. Graceful without."""
    prompt = ("Summarize these Polymarket markets in 5 bullets: what moved, why it might matter, "
              "risks. No trading recommendations, no profit promises.\n" + json.dumps(normalize_markets(rows)[:10]))
    try:
        if os.getenv("OPENAI_API_KEY"):
            d = fetch("https://api.openai.com/v1/chat/completions",
                {"Authorization":f"Bearer {os.environ['OPENAI_API_KEY']}","Content-Type":"application/json"},
                json.dumps({"model":os.getenv("OPENAI_MODEL","gpt-4o-mini"),"messages":[{"role":"user","content":prompt}]}).encode(), "POST")
            return d["choices"][0]["message"]["content"]
        if os.getenv("ANTHROPIC_API_KEY"):
            d = fetch("https://api.anthropic.com/v1/messages",
                {"x-api-key":os.environ["ANTHROPIC_API_KEY"],"anthropic-version":"2023-06-01","Content-Type":"application/json"},
                json.dumps({"model":os.getenv("ANTHROPIC_MODEL","claude-3-5-haiku-latest"),"max_tokens":600,"messages":[{"role":"user","content":prompt}]}).encode(), "POST")
            return "".join(b.get("text","") for b in d.get("content",[]))
        if os.getenv("GEMINI_API_KEY"):
            model = os.getenv("GEMINI_MODEL","gemini-2.0-flash")
            d = fetch(f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={os.environ['GEMINI_API_KEY']}",
                {"Content-Type":"application/json"}, json.dumps({"contents":[{"parts":[{"text":prompt}]}]}).encode(), "POST")
            return d["candidates"][0]["content"]["parts"][0]["text"]
    except Exception as e:
        return f"AI summary failed ({e}). Showing raw signals instead."
    return "No AI key set. Set OPENAI_API_KEY, ANTHROPIC_API_KEY, or GEMINI_API_KEY for an AI summary."

def main(argv=None):
    p = argparse.ArgumentParser(prog="polymarket-tracker", description="Live Polymarket tracker (read-only, no auto-trading).")
    sub = p.add_subparsers(dest="cmd", required=True)
    def add(name, help_):
        a = sub.add_parser(name, help=help_); a.add_argument("--limit", type=int, default=10)
        a.add_argument("--json", action="store_true"); a.add_argument("--csv", action="store_true")
        a.add_argument("--out", help="export file path"); return a
    add("markets","Top markets by 24h volume")
    b = add("leaderboard","Top traders"); b.add_argument("--period",choices=["day","week","month","all"],default="month")
    b.add_argument("--sort",choices=["PNL","VOLUME"],default="PNL"); b.add_argument("--category",default="overall")
    c = sub.add_parser("search",help="Search markets"); c.add_argument("query"); c.add_argument("--limit",type=int,default=10); c.add_argument("--json",action="store_true")
    w = sub.add_parser("watch",help="Live polling alerts on price moves")
    w.add_argument("--limit",type=int,default=10); w.add_argument("--interval",type=int); w.add_argument("--threshold",type=float,help="move in percentage points")
    w.add_argument("--iterations",type=int,help="stop after N polls (default: forever)"); w.add_argument("--config",default="config.json")
    wh = add("whales","Recent large trades"); wh.add_argument("--min-usd",type=float,default=5000)
    add("signals","Heuristic edge/mispricing flags")
    add("summary","AI summary if API key set, else raw signals")
    pk = sub.add_parser("pick",help="ONE heuristic candidate (not financial advice, stake capped 2%%)")
    pk.add_argument("--bankroll",type=float,default=100.0,help="bankroll in USD (default 100)")
    pk.add_argument("--limit",type=int,default=50,help="markets to scan (default 50)")
    pk.add_argument("--json",action="store_true")
    ab = add("arb","NegRisk multi-outcome arb scan (gross edge, leg risk)")
    ab.set_defaults(limit=50); ab.add_argument("--min-edge",type=float,default=0.005); ab.add_argument("--fee-buffer",type=float,default=0.01)
    lq = add("liquidity","Neglected-market liquidity scanner"); lq.set_defaults(limit=200); lq.add_argument("--min-liquidity",type=float,default=10000)
    ln = sub.add_parser("lanes",help="Wallet/category lane stats + copy-delay sim (paper only)")
    ln.add_argument("--wallet",help="proxy wallet 0x... (default: recent trades overall)")
    ln.add_argument("--category",default="overall",help="leaderboard category to pick top wallet if --top")
    ln.add_argument("--top",action="store_true",help="use #1 leaderboard wallet for --category/--period")
    ln.add_argument("--period",choices=["day","week","month","all"],default="month")
    ln.add_argument("--limit",type=int,default=500); ln.add_argument("--min-usd",type=float,default=5000)
    ln.add_argument("--max-price",type=float,default=0.85); ln.add_argument("--delay-minutes",type=float,default=5)
    ln.add_argument("--db",help="optional SQLite ledger for observed delayed-quote replay")
    ln.add_argument("--json",action="store_true"); ln.add_argument("--csv",action="store_true"); ln.add_argument("--out")
    pp = sub.add_parser("paper",help="Paper-trade log: log picks, evaluate markouts/calibration")
    pp.add_argument("action",choices=["log","run","list","evaluate","sample","settle","report","performance","validate","forecast","stream","stream-report","health","backup","replay","odds-compare","study-start","study-report","export"])
    pp.add_argument("--file",default=PAPER_DEFAULT); pp.add_argument("--bankroll",type=float,default=100.0)
    pp.add_argument("--limit",type=int,default=50); pp.add_argument("--json",action="store_true")
    pp.add_argument("--db",help="SQLite paper ledger (default paper.sqlite3)")
    pp.add_argument("--latency-seconds",type=float,default=5)
    pp.add_argument("--fee-bps",type=float,help="explicit flat fee assumption for simulation, not an exchange fee quote")
    pp.add_argument("--out",help="CSV output file for paper export")
    pp.add_argument("--interval-seconds",type=int,default=60,help="paper run target cadence (15–3600, default 60)")
    pp.add_argument("--cycles",type=int,help="paper run finite cycles; default continuous until stopped")
    pp.add_argument("--max-candidates",type=int,default=3,help="paper run maximum distinct candidate events per cycle")
    pp.add_argument("--stream-seconds",type=int,default=120,help="bounded public WebSocket capture duration")
    pp.add_argument("--paired",action="store_true",help="capture both outcomes for matched replay")
    pp.add_argument("--stream-assets",type=int,default=12,help="max distinct events in fixed stream sample")
    pp.add_argument("--sample-seconds",type=int,default=5,help="stream research sampling interval")
    pp.add_argument("--stream-run",type=int,help="stream report run ID; defaults to latest")
    pp.add_argument("--require-fresh",choices=["scan","stream"],help="health exits nonzero for stale data")
    pp.add_argument("--replay-latency",type=int,default=5)
    pp.add_argument("--replay-horizon",type=int,default=15)
    pp.add_argument("--replay-budget",type=float,default=2)
    pp.add_argument("--odds-file",help="CSV of externally observed paired decimal odds")
    pp.add_argument("--odds-max-age",type=int,default=120)
    pp.add_argument("--study-strategy",help="exact immutable shadow strategy version")
    pp.add_argument("--study-days",type=int,default=30)
    pp.add_argument("--study-followup-days",type=int,default=30)
    pp.add_argument("--study-mode",choices=["raw","shrink"],default="raw")
    cp = add("coverage","Audit field completeness for sampled active markets"); cp.set_defaults(limit=200)
    args = p.parse_args(argv)
    try:
        if args.cmd in ("markets","signals","summary"):
            rows = top_markets(args.limit); norm = normalize_markets(rows)
            if args.json or args.csv or args.out:
                export(norm, "csv" if args.csv else "json", args.out); return 0
            for i,(m,n) in enumerate(zip(rows,norm),1):
                print(f"{i}. {n['question']} Yes {n['yes_pct']}%  vol24h {fmt_money(n['volume24hr'])}" + (f"  [{n['signals']}]" if n['signals'] else ""))
            if args.cmd in ("signals","summary"): print(DISCLAIMER)
            if args.cmd == "summary": print("\n"+ai_summary(rows))
        elif args.cmd == "leaderboard":
            rows = leaderboard(args.limit,args.period,args.sort,args.category)
            if args.json or args.csv or args.out: export(rows,"csv" if args.csv else "json",args.out); return 0
            for r in rows: print(f"#{r.get('rank','?')} {r.get('user_name') or r.get('user_id','?')}  PnL {fmt_money(r.get('pnl'))}  vol {fmt_money(r.get('volume'))}")
        elif args.cmd == "whales":
            rows = recent_trades(args.limit,args.min_usd)
            slim = [{"title":r.get("title"),"side":r.get("side"),"outcome":r.get("outcome"),"price":r.get("price"),"notional_usd":round(r["notional_usd"],2),"wallet":r.get("proxy_wallet"),"name":r.get("name") or r.get("pseudonym")} for r in rows]
            if args.json or args.csv or args.out: export(slim,"csv" if args.csv else "json",args.out); return 0
            if not slim: print(f"No trades >= {fmt_money(args.min_usd)} in recent sample. Lower --min-usd.")
            for r in slim: print(f"{fmt_money(r['notional_usd'])} {r['side']} {r['outcome']} @ {r['price']}  {r['title']}  {r['name'] or (r['wallet'] or '')[:10]}")
        elif args.cmd == "pick":
            if args.bankroll <= 0: print("Error: --bankroll must be > 0",file=sys.stderr); return 2
            rows = top_markets(args.limit)
            try: trades = recent_trades(100, 500)
            except Exception: trades = []  # whale flow optional
            p = pick_candidate(rows, trades, args.bankroll)
            print(json.dumps(p,indent=2) if args.json else format_pick(p))
        elif args.cmd == "arb":
            rows = arb_scan(top_events(args.limit), args.min_edge, args.fee_buffer)
            if args.json or args.csv or args.out: export(rows,"csv" if args.csv else "json",args.out); return 0
            if not rows: print("No negRisk arb >= min-edge in scanned events. Efficient is normal.")
            for r in rows:
                print(f"{r['direction']} edge_after_buffer {r['edge_after_buffer']*100:+.2f}%  sum_ask {r['sum_ask']} sum_bid {r['sum_bid']}  {r['n_legs']} legs  min_leg_liq {fmt_money(r['min_leg_liquidity'])}  {r['event']}" + ("  [AUGMENTED negRisk: outcome set may grow]" if r["neg_risk_augmented"] else ""))
                for l in r["legs"]: print(f"    {l['outcome']}: yes {l['yes']} bid {l['best_bid']} ask {l['best_ask']}")
            print("Gross edges only. Leg/execution risk, fees and slippage can erase them. "+DISCLAIMER)
        elif args.cmd == "liquidity":
            rows = liquidity_scan(top_markets(args.limit), args.min_liquidity)
            if args.json or args.csv or args.out: export(rows,"csv" if args.csv else "json",args.out); return 0
            for i,r in enumerate(rows,1):
                print(f"{i}. neglected {r['neglected_score']}/100  {r['question']} Yes {r['yes_pct']}% liq {fmt_money(r['liquidity'])} vol24h {fmt_money(r['volume24hr'])} vol/liq {r['volume_liquidity_ratio']} spread {r['spread']} age {r['updated_age_min']}m")
            print("Neglected = liquid but quiet/wide/stale. Neglected is not the same as mispriced. "+DISCLAIMER)
        elif args.cmd == "lanes":
            wallet = args.wallet
            if args.top and not wallet:
                lb = leaderboard(1,args.period,"PNL",args.category)
                wallet = lb[0].get("user_id") if lb else None
                if not (args.json or args.csv or args.out): print(f"Top {args.category}/{args.period} wallet: {lb[0].get('user_name') if lb else '?'} {wallet}")
                if not wallet: raise ValueError("leaderboard returned no wallet identifier")
            if wallet:
                trades, complete = PublicData(fetch).wallet_history(wallet,args.limit)
                for t in trades: t["notional_usd"]=_f(t.get("size"))*_f(t.get("price"))
            else:
                trades, complete = recent_trades(args.limit,0), False
            result = lane_stats(trades,args.min_usd,args.max_price,args.delay_minutes)
            result["observed_exposure"]=wallet_exposure(trades,classify_category,args.min_usd)
            if args.db:
                with Ledger(args.db) as ledger:
                    result["recorded_delay_replay"]=ledger.delayed_wallet_markouts(result["observed_exposure"]["accumulation_events"],args.delay_minutes)
            result["pagination_exhausted"]=complete
            result["history_note"]="Cursor exhaustion is not proof of complete account inventory; no transfers or prior positions included."
            if args.json or args.out: export(result,"json",args.out); return 0
            if args.csv: export(result["categories"],"csv",args.out); return 0
            print(f"Lane stats from {len(trades)} trades" + (f" wallet {wallet}" if wallet else " (recent overall)"))
            for c in result["categories"]:
                print(f"  {c['category']}: {c['trades']} trades, notional {fmt_money(c['notional'])}, buy {c['buy_pct']}%, avg price {c['avg_price']}, copy-eligible {c['copy_eligible']}")
            print(f"Copy-eligible (BUY >={fmt_money(args.min_usd)}, <={args.max_price}, one per game): {len(result['copy_eligible_trades'])}")
            for t in result["copy_eligible_trades"][:10]:
                print(f"  {fmt_money(t['notional_usd'])} {t['outcome']} @ {t['price']} -> sim copy @ {t['sim_copy_price_after_delay']} after {args.delay_minutes}min delay  [{t['category']}] {t['title']}")
            print(f"Observed net exposure: {len(result['observed_exposure']['positions'])} asset positions, {len(result['observed_exposure']['accumulation_events'])} cumulative threshold crossings.")
            if args.db: print(f"Recorded delayed quote matches: {result['recorded_delay_replay']['observed']}")
            print(result["history_note"]); print(result["delay_simulation"]["note"]); print(result["note"]); print(DISCLAIMER)
        elif args.cmd == "paper":
            paper_command(args)
        elif args.cmd == "coverage":
            result=coverage_report(top_markets(args.limit),time.time())
            if args.csv: export(result["markets"],"csv",args.out)
            else: export(result,"json",args.out)
        elif args.cmd == "watch":
            cfg = load_config(args.config)
            watch(args.limit, args.interval or cfg["interval_seconds"], args.threshold if args.threshold is not None else cfg["move_threshold_pts"], args.iterations, cfg["watchlist"])
        else:
            data = search_markets(args.query,args.limit)
            print(json.dumps(data,indent=2) if args.json else "\n".join(e.get("title","?") for e in data.get("events",[])) or "No events found.")
    except KeyboardInterrupt:
        print("\nStopped."); return 0
    except Exception as e:
        print(f"Error: {e}",file=sys.stderr); return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
