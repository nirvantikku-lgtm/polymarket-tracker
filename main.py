#!/usr/bin/env python3
"""Polymarket Tracker - public Gamma/Data APIs, no auth, no trading."""
import argparse, json, sys, urllib.parse, urllib.request

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"

def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": "polymarket-tracker/0.1"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())

def top_markets(limit=10):
    q = urllib.parse.urlencode({"active": "true", "closed": "false",
        "order": "volume24hr", "ascending": "false", "limit": limit})
    return fetch(f"{GAMMA}/markets?{q}")

def leaderboard(limit=10, period="month", sort_by="PNL", category="overall"):
    q = urllib.parse.urlencode({"time_period": period, "sort_by": sort_by,
        "category": category, "limit": limit})
    data = fetch(f"{DATA}/v2/leaderboard?{q}")
    return data.get("data", data) if isinstance(data, dict) else data

def search_markets(query, limit=10):
    q = urllib.parse.urlencode({"q": query, "limit_per_type": limit})
    return fetch(f"{GAMMA}/public-search?{q}")

def fmt_money(v):
    try: return f"${float(v):,.0f}"
    except (TypeError, ValueError): return str(v)

def parse_prices(m):
    raw = m.get("outcomePrices") or "[]"
    try: return json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError: return []

def main(argv=None):
    p = argparse.ArgumentParser(prog="polymarket-tracker",
        description="Track Polymarket top markets and profitable traders (public APIs, read-only).")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("markets", help="Top markets by 24h volume")
    a.add_argument("--limit", type=int, default=10); a.add_argument("--json", action="store_true")
    b = sub.add_parser("leaderboard", help="Top traders by PnL/volume")
    b.add_argument("--limit", type=int, default=10)
    b.add_argument("--period", choices=["day","week","month","all"], default="month")
    b.add_argument("--sort", choices=["PNL","VOLUME"], default="PNL")
    b.add_argument("--category", default="overall"); b.add_argument("--json", action="store_true")
    c = sub.add_parser("search", help="Search markets/events")
    c.add_argument("query"); c.add_argument("--limit", type=int, default=10)
    c.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        if args.cmd == "markets":
            rows = top_markets(args.limit)
            if args.json: print(json.dumps(rows, indent=2)); return 0
            for i, m in enumerate(rows, 1):
                prices = parse_prices(m)
                yes = f" Yes {float(prices[0])*100:.1f}%" if prices else ""
                print(f"{i}. {m.get('question','?')}{yes}  vol24h {fmt_money(m.get('volume24hr'))}")
        elif args.cmd == "leaderboard":
            rows = leaderboard(args.limit, args.period, args.sort, args.category)
            if args.json: print(json.dumps(rows, indent=2)); return 0
            for r in rows:
                print(f"#{r.get('rank','?')} {r.get('user_name') or r.get('user_id','?')}  "
                      f"PnL {fmt_money(r.get('pnl'))}  vol {fmt_money(r.get('volume'))}")
        else:
            data = search_markets(args.query, args.limit)
            print(json.dumps(data, indent=2) if args.json else
                  "\n".join(e.get("title","?") for e in data.get("events", [])) or "No events found.")
    except Exception as e:
        print(f"Error: {e}", file=sys.stderr); return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
