"""Read-only localhost dashboard for local paper/research databases."""
from __future__ import annotations

import argparse
import html
import json
import sqlite3
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import quote

STALE_AFTER_SECONDS = 300


def utc_iso(ts=None):
    return datetime.fromtimestamp(time.time() if ts is None else ts, timezone.utc).isoformat()


def default_databases(root="."):
    root = Path(root)
    return {
        "paper": root / "paper.sqlite3",
        "lab_moderate": root / "lab" / "lab-moderate.sqlite3",
        "lab_experimental": root / "lab" / "lab-experimental.sqlite3",
        "lab_control": root / "lab" / "lab-control.sqlite3",
        "arb_research": root / "arb-lab.sqlite3",
        "dip_arb": root / "dip-arb.sqlite3",
        "smart_money": root / "smart-money.sqlite3",
        "sports_odds": root / "sports-odds.sqlite3",
        "news_agent": root / "news-agent.sqlite3",
    }


def _connect_ro(path):
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError
    uri = "file:" + quote(str(path), safe="/") + "?mode=ro"
    db = sqlite3.connect(uri, uri=True, timeout=0.2)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def _table(db, name):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _columns(db, table):
    return {r[1] for r in db.execute(f'PRAGMA table_info("{table}")')}


def _read_db(path, callback):
    try:
        db = _connect_ro(path)
    except FileNotFoundError:
        return {"status": "missing", "reason": "database file not found"}
    except sqlite3.OperationalError:
        return {"status": "unavailable", "reason": "database unavailable or locked"}
    except (OSError, ValueError):
        return {"status": "unavailable", "reason": "database unavailable"}
    try:
        return {"status": "available", **callback(db)}
    except sqlite3.DatabaseError:
        return {"status": "unavailable", "reason": "database corrupt or schema unavailable"}
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"status": "unavailable", "reason": "database schema unavailable"}
    finally:
        db.close()


def _freshness(ts, now, stale_after=STALE_AFTER_SECONDS):
    if ts is None:
        return {"status": "stale", "age_seconds": None}
    try:
        age = max(0.0, now - float(ts))
    except (TypeError, ValueError, OverflowError):
        return {"status": "stale", "age_seconds": None}
    return {"status": "fresh" if age <= stale_after else "stale", "age_seconds": round(age, 1)}


def _paper_db(db, now):
    if not _table(db, "signals"):
        raise sqlite3.DatabaseError("missing table")
    rows = [dict(r) for r in db.execute("SELECT status,fill,payout,settled_at FROM signals WHERE fill IS NOT NULL")]
    initial = None
    if _table(db, "account"):
        row = db.execute("SELECT initial_cash FROM account WHERE id=1").fetchone()
        initial = float(row[0]) if row else None
    total_cost = 0.0
    pnl = 0.0
    wins = losses = settled = open_count = 0
    for row in rows:
        try:
            fill = json.loads(row["fill"])
            cost = float(fill["total_cost"])
            total_cost += cost
            if row["payout"] is not None:
                settled += 1
                profit = float(fill["shares"]) * float(row["payout"]) - cost
                pnl += profit
                wins += profit > 0
                losses += profit < 0
            else:
                open_count += 1
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            continue
    available = initial - total_cost if initial is not None else None
    if initial is not None:
        for row in rows:
            if row["payout"] is not None:
                try:
                    fill = json.loads(row["fill"])
                    available += float(fill["shares"]) * float(row["payout"])
                except (ValueError, TypeError, KeyError, json.JSONDecodeError):
                    pass
    last_scan = None
    if _table(db, "scan_runs"):
        cols = _columns(db, "scan_runs")
        if "completed_at" in cols:
            last_scan = db.execute("SELECT max(completed_at) FROM scan_runs").fetchone()[0]
    studies = []
    if _table(db, "forecast_studies"):
        for row in db.execute("SELECT strategy,created_at,enroll_until,evaluate_at,final_report FROM forecast_studies ORDER BY created_at DESC LIMIT 5"):
            current = dict(row)
            if current["final_report"]:
                status = "finalized"
            else:
                status = "enrolling" if now < current["enroll_until"] else "awaiting fixed evaluation"
            studies.append({"strategy": current["strategy"], "status": status,
                            "created_at": utc_iso(current["created_at"])})
    return {"initial_balance": initial, "available_balance": available, "open_trades": open_count,
            "settled_trades": settled, "realized_pnl": round(pnl, 6), "wins": wins,
            "losses": losses, "latest_forward_studies": studies,
            "latest_scan": utc_iso(last_scan) if last_scan is not None else None,
            "freshness": _freshness(last_scan, now)}


def _lab_group(paths, now):
    portfolios = {}
    for name, path in paths.items():
        result = _read_db(path, lambda db: _paper_db(db, now))
        portfolios[name] = result
    any_available = any(v.get("status") == "available" for v in portfolios.values())
    return {"status": "available" if any_available else "missing", "portfolios": portfolios}


def _arb_db(db, now):
    out = {}
    if _table(db, "arb_quotes"):
        counts = dict(db.execute("SELECT status,count(*) FROM arb_quotes GROUP BY status").fetchall())
        out["recent_signals"] = counts
    else:
        out["recent_signals"] = {}
    if _table(db, "arb_trials"):
        out["trial_outcomes"] = dict(db.execute("SELECT status,count(*) FROM arb_trials GROUP BY status").fetchall())
    else:
        out["trial_outcomes"] = {}
    out["freshness"] = {"status": "stale", "age_seconds": None}
    if _table(db, "arb_scans"):
        row = db.execute("SELECT max(completed) FROM arb_scans").fetchone()[0]
        out["latest_scan"] = utc_iso(row) if row else None
        out["freshness"] = _freshness(row, now)
    else:
        out["latest_scan"] = None
    return out


def _dip_db(db, now):
    if not _table(db, "dip_arb_events"):
        raise sqlite3.DatabaseError("missing table")
    rows = list(db.execute("SELECT timestamp,leg_status,exit_or_settlement_pnl,details_json FROM dip_arb_events ORDER BY id DESC LIMIT 500"))
    statuses = {}
    pnl = 0.0
    newest = None
    for row in rows:
        statuses[row["leg_status"]] = statuses.get(row["leg_status"], 0) + 1
        newest = newest or row["timestamp"]
        if row["exit_or_settlement_pnl"] is not None:
            try: pnl += float(row["exit_or_settlement_pnl"])
            except (ValueError, TypeError): pass
    cash = drawdown = None
    if _table(db, "dip_arb_runs"):
        run = db.execute("SELECT starting_cash,config_json FROM dip_arb_runs ORDER BY id DESC LIMIT 1").fetchone()
        if run:
            cash = float(run["starting_cash"])
            # Reconstruct available virtual cash from recorded cash_after markers when present.
            for row in reversed(rows):
                try:
                    details = json.loads(row["details_json"])
                    if "cash_after" in details:
                        cash = float(details["cash_after"])
                        break
                except (ValueError, TypeError, json.JSONDecodeError): pass
            drawdown = max(0.0, -pnl)
    return {"recent_events": len(rows), "leg_status_counts": statuses,
            "stop_outs": sum(v for k, v in statuses.items() if "STOP_OUT" in k),
            "virtual_cash": cash, "realized_pnl": round(pnl, 6), "max_drawdown": drawdown,
            "latest_event": newest, "freshness": _freshness(_utc_epoch(newest), now)}


def _utc_epoch(value):
    if not value: return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, OverflowError): return None


def _smart_money_db(db, now):
    if not _table(db, "wallet_scores"):
        raise sqlite3.DatabaseError("missing table")
    counts = dict(db.execute("SELECT status,count(*) FROM wallet_scores GROUP BY status").fetchall())
    last = db.execute("SELECT max(scored_at) FROM wallet_scores").fetchone()[0]
    if _table(db, "wallet_scans"):
        last_scan = db.execute("SELECT max(completed) FROM wallet_scans").fetchone()[0]
    else:
        last_scan = None
    return {"wallet_counts": counts, "ranked": counts.get("ranked", 0),
            "insufficient_sample": counts.get("insufficient_sample", 0),
            "latest_cycle": utc_iso(last_scan or last) if (last_scan or last) else None,
            "freshness": _freshness(last_scan or last, now)}


def _sports_db(db, now):
    if not _table(db, "sports_odds_scans"):
        raise sqlite3.DatabaseError("missing table")
    row = db.execute("SELECT completed,summary FROM sports_odds_scans ORDER BY id DESC LIMIT 1").fetchone()
    edges = db.execute("SELECT count(*) FROM edge_signals WHERE status='EDGE'").fetchone()[0] if _table(db, "edge_signals") else 0
    rejections = dict(db.execute("SELECT status,count(*) FROM edge_signals WHERE status<>'EDGE' GROUP BY status").fetchall()) if _table(db, "edge_signals") else {}
    summary = json.loads(row["summary"]) if row else {}
    status = "error" if summary.get("error") else next(iter(summary.get("status_counts", {})), "unknown")
    return {"latest_scan_status": status, "latest_scan": utc_iso(row["completed"]) if row else None,
            "qualifying_edges": edges, "gate_rejections": rejections,
            "freshness": _freshness(row["completed"] if row else None, now)}


def _news_db(db, now):
    if not _table(db, "news_research"):
        raise sqlite3.DatabaseError("missing table")
    rows = list(db.execute("SELECT timestamp,independent_source_count,heuristic_prob,market_resolved_outcome,decision FROM news_research ORDER BY rowid DESC LIMIT 100"))
    latest = rows[0]["timestamp"] if rows else None
    recent = [{"timestamp": r["timestamp"], "independent_source_count": r["independent_source_count"],
               "heuristic_prob": r["heuristic_prob"], "resolution_status": "resolved" if r["market_resolved_outcome"] is not None else "unresolved",
               "decision": r["decision"]} for r in rows[:10]]
    return {"recent_records": len(rows), "source_counts": [r["independent_source_count"] for r in rows[:10]],
            "recent": recent, "latest_record": latest,
            "freshness": _freshness(_utc_epoch(latest), now)}


def aggregate_status(databases=None, *, now=None, stale_after=STALE_AFTER_SECONDS):
    """Aggregate only fixed research metrics using read-only SQLite connections."""
    now = time.time() if now is None else float(now)
    paths = default_databases() if databases is None else {k: Path(v) for k, v in databases.items()}
    result = {"generated_at": utc_iso(now), "mode": "PAPER_RESEARCH_READ_ONLY", "live_trading": False,
              "paper": _read_db(paths.get("paper", ""), lambda db: _paper_db(db, now)),
              "lab": _lab_group({k: paths.get(k, "") for k in ("lab_moderate", "lab_experimental", "lab_control")}, now),
              "arb_research": _read_db(paths.get("arb_research", ""), lambda db: _arb_db(db, now)),
              "dip_arb": _read_db(paths.get("dip_arb", ""), lambda db: _dip_db(db, now)),
              "smart_money": _read_db(paths.get("smart_money", ""), lambda db: _smart_money_db(db, now)),
              "sports_odds": _read_db(paths.get("sports_odds", ""), lambda db: _sports_db(db, now)),
              "news_agent": _read_db(paths.get("news_agent", ""), lambda db: _news_db(db, now))}
    # Consistently apply caller's staleness threshold to all component freshness data.
    def apply(node):
        if isinstance(node, dict):
            fresh = node.get("freshness")
            if isinstance(fresh, dict) and "age_seconds" in fresh:
                age = fresh["age_seconds"]
                fresh["status"] = "fresh" if age is not None and age <= stale_after else "stale"
            for value in node.values(): apply(value)
        elif isinstance(node, list):
            for value in node: apply(value)
    apply(result)
    return result


HTML = """<!doctype html><html><head><meta charset=utf-8><meta name=viewport content="width=device-width,initial-scale=1"><title>Polymarket Research Dashboard</title>
<style>body{font:15px system-ui,sans-serif;background:#101827;color:#e5edf7;margin:0;padding:24px}h1{margin:0 0 8px}.muted{color:#9aabc0}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px;margin-top:20px}.card{background:#192538;border:1px solid #2b3b52;border-radius:10px;padding:16px}.badge{display:inline-block;padding:3px 9px;border-radius:12px;background:#526174}.fresh{background:#136b50}.stale,.missing,.unavailable{background:#9a5622}.error{color:#ffb49f}pre{white-space:pre-wrap;overflow-wrap:anywhere;color:#d4e3f5}small{color:#9aabc0}</style></head>
<body><h1>Polymarket Research Dashboard</h1><div class=muted>Local read-only view · research only · refreshes every 15 seconds</div><div id=updated class=muted></div><div id=cards class=grid></div>
<script>async function refresh(){try{const r=await fetch('/api/status',{cache:'no-store'});const d=await r.json();document.getElementById('updated').textContent='Generated '+d.generated_at;const c=document.getElementById('cards');c.innerHTML='';for(const [name,data] of Object.entries(d)){if(name==='generated_at'||name==='mode'||name==='live_trading')continue;const card=document.createElement('section');card.className='card';const state=data.status||((data.freshness||{}).status)||'summary';card.innerHTML='<h2>'+name.replaceAll('_',' ')+' <span class="badge '+state+'">'+state+'</span></h2><pre></pre>';card.querySelector('pre').textContent=JSON.stringify(data,null,2);c.appendChild(card)}}catch(e){document.getElementById('updated').textContent='Dashboard API unavailable';}}refresh();setInterval(refresh,15000);</script></body></html>"""


class DashboardHandler(BaseHTTPRequestHandler):
    databases = None
    stale_after = STALE_AFTER_SECONDS

    def do_GET(self):
        if self.path.split("?", 1)[0] == "/api/status":
            body = json.dumps(aggregate_status(self.databases, stale_after=self.stale_after), sort_keys=True).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
        elif self.path.split("?", 1)[0] == "/":
            body = HTML.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        else:
            body = b'{"error":"not found"}'
            self.send_response(404)
            self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        # No request values, query strings, or potentially secret-bearing URLs in logs.
        print(f"dashboard request {self.command} {self.path.split('?',1)[0]} status={args[1] if len(args)>1 else 'unknown'}")


def create_server(databases=None, port=8765, stale_after=STALE_AFTER_SECONDS):
    class Handler(DashboardHandler):
        pass
    Handler.databases = databases
    Handler.stale_after = stale_after
    return HTTPServer(("127.0.0.1", int(port)), Handler)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", help="directory containing local research databases")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--stale-after", type=float, default=STALE_AFTER_SECONDS)
    parser.add_argument("--once", "--dump-json", action="store_true", dest="dump_json",
                        help="print one aggregate JSON snapshot and exit")
    args = parser.parse_args(argv)
    databases = default_databases(args.root)
    if args.dump_json:
        print(json.dumps(aggregate_status(databases, stale_after=args.stale_after), indent=2, sort_keys=True))
        return 0
    if not 0 < args.port < 65536 or args.stale_after <= 0:
        parser.error("port or stale threshold out of range")
    server = create_server(databases, args.port, args.stale_after)
    print(f"dashboard listening on http://127.0.0.1:{args.port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
