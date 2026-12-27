#!/usr/bin/env python3
"""Polymarket Tracker v0.2 - live, read-only. No trading, not financial advice."""
import argparse, csv, io, json, os, sys, time, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"
DISCLAIMER = "Signals are simple heuristics, NOT financial advice. No guaranteed profits."

def fetch(url, headers=None, data=None, method=None):
    h = {"User-Agent": "polymarket-tracker/0.2"}
    if headers: h.update(headers)
    req = urllib.request.Request(url, headers=h, data=data, method=method)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode())

def top_markets(limit=10):
    q = urllib.parse.urlencode({"active":"true","closed":"false","order":"volume24hr","ascending":"false","limit":limit})
    return fetch(f"{GAMMA}/markets?{q}")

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
