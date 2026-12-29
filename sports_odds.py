"""Public-data-only independent sportsbook odds comparison diagnostic, not a trading account."""
import argparse
import json
import math
import os
import re
import sqlite3
import time
from collections import Counter
from decimal import Decimal as D
from pathlib import Path
from statistics import median
from urllib.parse import urlencode

from odds import devig
from research import (PublicData, audit_market, canonical, decimal, epoch,
                      fee_assumption, fingerprint, simulate_buy, validate_book)

DEFAULT_NOTIONAL = D("25")
DEFAULT_FEE_BPS = D("100")  # Explicit assumed flat taker fee when market schedule is absent.
DEFAULT_MIN_BOOKS = 2
DEFAULT_MAX_ODDS_AGE = 120
DEFAULT_MIN_EDGE = 0.02
DEFAULT_MAX_DISPERSION = 0.10
DEFAULT_MAX_SPREAD = D("0.08")
DEFAULT_START_WINDOW_SECONDS = 3600

ODDS_API_BASE = "https://api.the-odds-api.com/v4"

NON_MONEYLINE_PATTERNS = re.compile(
    r"\b("
    r"over/under|over\s+\d|under\s+\d|total\s+points|total\s+goals|total\s+runs|"
    r"spread|handicap|points|rebounds|assists|touchdowns|yards|strikeouts|"
    r"home\s+runs|saves|mvp|champion|championship|playoffs|division|conference|"
    r"rookie\s+of|coach\s+of|draft|props?|first\s+scorer|anytime\s+scorer"
    r")\b",
    re.IGNORECASE,
)

TEAM_STOPWORDS = {
    "the", "fc", "sc", "cf", "ac", "afc", "club", "team",
    "basketball", "football", "baseball", "hockey", "soccer",
}

TEAM_ALIASES = {
    "la": "los angeles",
    "l.a.": "los angeles",
    "ny": "new york",
    "n.y.": "new york",
    "sf": "san francisco",
    "gs": "golden state",
    "okc": "oklahoma city",
    "kc": "kansas city",
    "tb": "tampa bay",
    "ne": "new england",
    "no": "new orleans",
    "phx": "phoenix",
    "phi": "philadelphia",
    "phila": "philadelphia",
    "chi": "chicago",
    "bos": "boston",
    "dal": "dallas",
    "den": "denver",
    "det": "detroit",
    "hou": "houston",
    "mia": "miami",
    "mil": "milwaukee",
    "min": "minnesota",
    "por": "portland",
    "sac": "sacramento",
    "sa": "san antonio",
    "tor": "toronto",
    "uta": "utah",
    "was": "washington",
    "wsh": "washington",
    "bk": "brooklyn",
    "bkn": "brooklyn",
    "atl": "atlanta",
    "cha": "charlotte",
    "cle": "cleveland",
    "ind": "indiana",
    "mem": "memphis",
    "orl": "orlando",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS sports_odds_scans (
 id INTEGER PRIMARY KEY, started REAL NOT NULL, completed REAL NOT NULL, summary TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS odds_snapshots (
 id INTEGER PRIMARY KEY, event_id TEXT NOT NULL, bookmaker TEXT NOT NULL,
 source_at REAL NOT NULL, observed_at REAL NOT NULL, source_key TEXT UNIQUE NOT NULL,
 data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS odds_snap_event_time ON odds_snapshots(event_id, source_at);
CREATE TABLE IF NOT EXISTS market_matches (
 id INTEGER PRIMARY KEY, condition_id TEXT NOT NULL, event_id TEXT,
 matched_at REAL NOT NULL, status TEXT NOT NULL, swapped INTEGER NOT NULL DEFAULT 0,
 data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS market_match_cond_time ON market_matches(condition_id, matched_at);
CREATE TABLE IF NOT EXISTS edge_signals (
 id INTEGER PRIMARY KEY, scan_id INTEGER REFERENCES sports_odds_scans(id),
 condition_id TEXT NOT NULL, asset_id TEXT, outcome TEXT,
 observed_at REAL NOT NULL, status TEXT NOT NULL,
 fair_prob REAL, effective_entry REAL, net_edge REAL,
 data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS edge_signals_status ON edge_signals(status, net_edge);
CREATE INDEX IF NOT EXISTS edge_signals_cond_time ON edge_signals(condition_id, observed_at);
"""


class Journal:
    def __init__(self, path):
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def scan(self, start, end, summary):
        with self.db:
            c = self.db.execute(
                "INSERT INTO sports_odds_scans(started,completed,summary) VALUES(?,?,?)",
                (start, end, canonical(summary)),
            )
        return c.lastrowid

    def update_scan(self, scan_id, end, summary):
        with self.db:
            self.db.execute(
                "UPDATE sports_odds_scans SET completed=?, summary=? WHERE id=?",
                (end, canonical(summary), scan_id),
            )

    def record_snapshot(self, event_id, bookmaker, source_at, observed_at, source_key, data):
        with self.db:
            c = self.db.execute(
                "INSERT OR IGNORE INTO odds_snapshots("
                "event_id,bookmaker,source_at,observed_at,source_key,data"
                ") VALUES(?,?,?,?,?,?)",
                (str(event_id), str(bookmaker), float(source_at), float(observed_at), source_key, canonical(data)),
            )
        return c.lastrowid if c.rowcount else None

    def record_match(self, condition_id, event_id, matched_at, status, swapped, data):
        with self.db:
            c = self.db.execute(
                "INSERT INTO market_matches("
                "condition_id,event_id,matched_at,status,swapped,data"
                ") VALUES(?,?,?,?,?,?)",
                (str(condition_id), str(event_id) if event_id else None,
                 float(matched_at), status, 1 if swapped else 0, canonical(data)),
            )
        return c.lastrowid

    def record_signal(self, scan_id, condition_id, asset_id, outcome, observed_at,
                      status, fair_prob, effective_entry, net_edge, data):
        with self.db:
            c = self.db.execute(
                "INSERT INTO edge_signals("
                "scan_id,condition_id,asset_id,outcome,observed_at,status,"
                "fair_prob,effective_entry,net_edge,data"
                ") VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    scan_id, str(condition_id),
                    str(asset_id) if asset_id is not None else None,
                    str(outcome) if outcome is not None else None,
                    float(observed_at), status,
                    float(fair_prob) if fair_prob is not None else None,
                    float(effective_entry) if effective_entry is not None else None,
                    float(net_edge) if net_edge is not None else None,
                    canonical(data),
                ),
            )
        return c.lastrowid


def odds_to_decimal(value, fmt="decimal"):
    """Convert decimal, American, or fractional odds into decimal odds (>1.0, <=1000)."""
    fmt = str(fmt).strip().lower()
    if fmt == "decimal":
        dec = float(decimal(value))
    elif fmt == "american":
        raw = str(value).strip()
        if raw.startswith("+"):
            raw = raw[1:]
        am = float(decimal(raw))
        if am == 0 or -100 < am < 100:
            raise ValueError("American odds must be <= -100 or >= +100")
        dec = (1.0 + am / 100.0) if am >= 100 else (1.0 + 100.0 / abs(am))
    elif fmt == "fractional":
        parts = str(value).strip().split("/")
        if len(parts) != 2:
            raise ValueError("Fractional odds must be in 'num/den' format")
        num = float(decimal(parts[0]))
        den = float(decimal(parts[1]))
        if num <= 0 or den <= 0:
            raise ValueError("Fractional odds numerator and denominator must be > 0")
        dec = 1.0 + num / den
    else:
        raise ValueError(f"Unsupported odds format: {fmt}")
    if not (math.isfinite(dec) and 1.0 < dec <= 1000.0):
        raise ValueError("Converted decimal odds out of valid bounds (1, 1000]")
    return dec


def odds_to_implied(value, fmt="decimal"):
    """Convert odds in decimal/american/fractional format to raw implied probability."""
    return 1.0 / odds_to_decimal(value, fmt=fmt)


def shin_devig(odds_a, odds_b):
    """Two-way Shin vig removal estimating insider-trading fraction z in [0, 1)."""
    o1, o2 = float(decimal(odds_a)), float(decimal(odds_b))
    if not (1.0 < o1 <= 1000.0 and 1.0 < o2 <= 1000.0):
        raise ValueError("invalid two-way decimal odds")
    q1, q2 = 1.0 / o1, 1.0 / o2
    total = q1 + q2
    if not (1.0 <= total <= 1.20):
        raise ValueError("overround outside declared 0-20% bounds")
    if abs(total - 1.0) < 1e-12:
        return {"prob_a": q1, "prob_b": q2, "z": 0.0}

    def probs_for_z(z):
        p1 = (math.sqrt(z * z + 4.0 * (1.0 - z) * (q1 * q1) / total) - z) / (2.0 * (1.0 - z))
        p2 = (math.sqrt(z * z + 4.0 * (1.0 - z) * (q2 * q2) / total) - z) / (2.0 * (1.0 - z))
        return p1, p2

    lo, hi = 0.0, 0.9999
    for _ in range(80):
        mid = (lo + hi) / 2.0
        p1, p2 = probs_for_z(mid)
        if p1 + p2 > 1.0:
            lo = mid
        else:
            hi = mid
    z_sol = (lo + hi) / 2.0
    p1, p2 = probs_for_z(z_sol)
    return {"prob_a": p1, "prob_b": p2, "z": z_sol}


def devig_two_way(odds_a, odds_b, fmt="decimal"):
    """Compute multiplicative, power (via odds.devig), and Shin vig-free probabilities."""
    d1 = odds_to_decimal(odds_a, fmt=fmt)
    d2 = odds_to_decimal(odds_b, fmt=fmt)
    base = devig(d1, d2)
    shin = shin_devig(d1, d2)
    return {
        "decimal_a": d1,
        "decimal_b": d2,
        "multiplicative": base["multiplicative"],
        "power": base["power"],
        "shin": shin["prob_a"],
        "shin_z": shin["z"],
        "overround": base["overround"],
    }


def build_consensus(quotes, now, min_books=DEFAULT_MIN_BOOKS,
                    max_odds_age=DEFAULT_MAX_ODDS_AGE,
                    max_dispersion=DEFAULT_MAX_DISPERSION):
    """Aggregate vig-free consensus across fresh bookmaker quotes with strict gates."""
    latest = {}
    stale_count = 0
    rejected_count = 0

    for q in quotes:
        try:
            book = str(q.get("bookmaker") or "").strip().lower()
            if not book:
                raise ValueError("missing bookmaker")
            source_at = epoch(q.get("source_at"))
            if source_at is None:
                raise ValueError("missing source timestamp")
            if source_at > now + 2.0:
                raise ValueError("future quote timestamp")
            if now - source_at > max_odds_age:
                stale_count += 1
                continue
            fmt = q.get("odds_format", "decimal")
            dv = devig_two_way(q["odds_a"], q["odds_b"], fmt=fmt)
            prev = latest.get(book)
            if prev is None or source_at > prev["source_at"]:
                latest[book] = dict(dv, bookmaker=book, source_at=source_at)
        except (ValueError, KeyError, TypeError, ArithmeticError):
            rejected_count += 1

    fresh_books = len(latest)
    if fresh_books == 0 and stale_count > 0:
        return {
            "status": "STALE_ODDS",
            "reason": f"all {stale_count} quotes older than {max_odds_age}s",
            "book_count": 0, "stale_count": stale_count, "rejected_count": rejected_count,
        }
    if fresh_books < min_books:
        return {
            "status": "INSUFFICIENT_BOOKS",
            "reason": f"only {fresh_books} fresh book(s); requires >= {min_books}",
            "book_count": fresh_books, "stale_count": stale_count, "rejected_count": rejected_count,
        }

    items = list(latest.values())
    mult_vals = [x["multiplicative"] for x in items]
    power_vals = [x["power"] for x in items]
    shin_vals = [x["shin"] for x in items]
    overrounds = [x["overround"] for x in items]

    p_mult = median(mult_vals)
    p_power = median(power_vals)
    p_shin = median(shin_vals)
    dispersion = max(mult_vals) - min(mult_vals)
    mad = median(abs(x - p_mult) for x in mult_vals)

    if dispersion > max_dispersion:
        return {
            "status": "DISPERSION_REJECTED",
            "reason": f"bookmaker dispersion {dispersion:.4f} exceeds {max_dispersion:.4f}",
            "book_count": fresh_books, "stale_count": stale_count, "rejected_count": rejected_count,
            "dispersion": round(dispersion, 6),
        }

    return {
        "status": "OK",
        "fair_prob_a": p_mult,
        "fair_prob_b": 1.0 - p_mult,
        "power_prob_a": p_power,
        "shin_prob_a": p_shin,
        "method_difference": abs(p_mult - p_power),
        "overround_median": median(overrounds),
        "dispersion": dispersion,
        "mad": mad,
        "book_count": fresh_books,
        "stale_count": stale_count,
        "rejected_count": rejected_count,
        "quotes": items,
    }


def normalize_team(name):
    """Normalize team name for matching while avoiding overly broad collisions."""
    if not isinstance(name, str):
        return ""
    s = name.lower().strip()
    s = re.sub(r"[^a-z0-9\s\.]", " ", s)
    raw_tokens = [t for t in s.split() if t]
    out = []
    for tok in raw_tokens:
        clean_tok = tok.strip(".")
        if clean_tok in TEAM_STOPWORDS:
            continue
        alias = TEAM_ALIASES.get(tok) or TEAM_ALIASES.get(clean_tok)
        if alias:
            out.extend(alias.split())
        else:
            out.append(clean_tok)
    return " ".join(out)


def _teams_match(poly_team, ext_team):
    a = normalize_team(poly_team)
    b = normalize_team(ext_team)
    if not a or not b:
        return False
    if a == b:
        return True
    at = set(a.split())
    bt = set(b.split())
    # Allow subset match only when the shorter name is at least 2 chars/tokens
    # or matches a distinctive mascot token (>= 4 chars) to avoid false matches.
    if len(at) == 1 and len(next(iter(at))) >= 4 and at.issubset(bt):
        return True
    if len(bt) == 1 and len(next(iter(bt))) >= 4 and bt.issubset(at):
        return True
    return False


def is_binary_moneyline_market(market, allow_non_moneyline=False):
    """Reject prop/spread/total/futures markets unless explicitly enabled."""
    text = f"{market.get('question') or ''} {market.get('slug') or ''} {market.get('title') or ''}"
    outcomes = market.get("outcomes") or []
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except ValueError:
            outcomes = []
    if len(outcomes) != 2:
        return False, "not binary"
    if not allow_non_moneyline and NON_MONEYLINE_PATTERNS.search(text):
        return False, "non-moneyline market (prop/spread/total/future)"
    # Reject generic Yes/No markets when question has no "vs" / "@" matchup indicator.
    low_outcomes = {str(o).strip().lower() for o in outcomes}
    if low_outcomes == {"yes", "no"} and not allow_non_moneyline:
        return False, "generic Yes/No market (not direct two-team moneyline)"
    return True, None


def _market_start_time(market):
    for field in ("gameStartTime", "startTime", "eventStartTime", "endDate"):
        ts = epoch(market.get(field))
        if ts is not None:
            return ts
    return None


def match_market_to_event(market, events, max_start_diff_seconds=DEFAULT_START_WINDOW_SECONDS,
                          allow_non_moneyline=False):
    """Match a Polymarket two-team moneyline market to an external sportsbook event."""
    ok, reason = is_binary_moneyline_market(market, allow_non_moneyline=allow_non_moneyline)
    if not ok:
        return {"status": "NON_MONEYLINE", "event": None, "swapped": False, "reason": reason}

    outcomes = market.get("outcomes") or []
    if isinstance(outcomes, str):
        outcomes = json.loads(outcomes)
    team_a, team_b = str(outcomes[0]), str(outcomes[1])
    m_start = _market_start_time(market)

    matches = []
    time_rejected = 0
    for ev in events:
        home = ev.get("home_team") or ""
        away = ev.get("away_team") or ""
        direct = _teams_match(team_a, home) and _teams_match(team_b, away)
        swapped = _teams_match(team_a, away) and _teams_match(team_b, home)
        if not (direct or swapped):
            continue
        ev_start = epoch(ev.get("commence_time"))
        if m_start is not None and ev_start is not None:
            if abs(m_start - ev_start) > max_start_diff_seconds:
                time_rejected += 1
                continue
        matches.append((ev, bool(swapped and not direct)))

    if len(matches) == 1:
        ev, is_swapped = matches[0]
        return {"status": "MATCHED", "event": ev, "swapped": is_swapped, "reason": None}
    if len(matches) > 1:
        return {"status": "AMBIGUOUS_MATCH", "event": None, "swapped": False,
                "reason": f"{len(matches)} external events matched"}
    if time_rejected > 0:
        return {"status": "TIME_MISMATCH", "event": None, "swapped": False,
                "reason": f"{time_rejected} team match(es) outside {max_start_diff_seconds}s start window"}
    return {"status": "UNMATCHED", "event": None, "swapped": False,
            "reason": "no matching external two-team event"}


def _fee_model_for_market(market, fee_bps=DEFAULT_FEE_BPS):
    try:
        model, note = fee_assumption(market)
        return model, note
    except ValueError:
        bps = decimal(fee_bps)
        return {"kind": "flat", "rate": str(bps / D("10000"))}, f"assumed flat {bps} bps taker fee"


def evaluate_executable_edge(market, asset_id, condition_id, book, fair_prob, now,
                             notional=DEFAULT_NOTIONAL, fee_bps=DEFAULT_FEE_BPS,
                             min_edge=DEFAULT_MIN_EDGE, max_book_age=30,
                             max_spread=DEFAULT_MAX_SPREAD):
    """Compare vig-free fair probability against executable Polymarket ask fill after fees & slippage."""
    try:
        bids, asks = validate_book(book, asset_id, condition_id, now, max_age=max_book_age)
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        return {"status": "BOOK_ERROR", "reason": str(exc), "fair_prob": fair_prob,
                "effective_entry": None, "net_edge": None}

    best_bid, best_ask = bids[0][0], asks[0][0]
    spread = best_ask - best_bid
    fee_model, fee_note = _fee_model_for_market(market, fee_bps=fee_bps)
    if spread > max_spread:
        return {
            "status": "WIDE_SPREAD",
            "reason": f"spread {spread} exceeds {max_spread}",
            "best_bid": str(best_bid), "best_ask": str(best_ask), "spread": str(spread),
            "fair_prob": fair_prob, "effective_entry": None, "net_edge": None,
            "fee_note": fee_note,
        }

    try:
        fill = simulate_buy(book, notional, fee_model, limit_price=D("0.99"))
    except (ValueError, KeyError, TypeError, ArithmeticError) as exc:
        return {
            "status": "BOOK_ERROR",
            "reason": str(exc),
            "best_bid": str(best_bid), "best_ask": str(best_ask), "spread": str(spread),
            "fair_prob": fair_prob, "effective_entry": None, "net_edge": None,
            "fee_note": fee_note,
        }

    avg_price = float(decimal(fill["average_price"]))
    shares = float(decimal(fill["shares"]))
    total_cost = float(decimal(fill["total_cost"]))
    fees = float(decimal(fill["fees"]))
    effective_entry = total_cost / shares
    slippage = (avg_price - float(best_ask)) / float(best_ask)
    gross_edge = float(fair_prob) - float(best_ask)
    net_edge = float(fair_prob) - effective_entry
    expected_roi = (net_edge / effective_entry) if effective_entry > 0 else 0.0
    status = "EDGE" if net_edge >= float(min_edge) else "NO_EDGE"

    return {
        "status": status,
        "reason": None if status == "EDGE" else f"net edge {net_edge:.4f} < {float(min_edge):.4f}",
        "fair_prob": round(float(fair_prob), 6),
        "best_bid": str(best_bid),
        "best_ask": str(best_ask),
        "spread": str(spread),
        "avg_fill_price": round(avg_price, 6),
        "effective_entry": round(effective_entry, 6),
        "slippage": round(slippage, 6),
        "shares": fill["shares"],
        "notional": fill["notional"],
        "fees": str(round(fees, 6)),
        "total_cost": fill["total_cost"],
        "gross_edge": round(gross_edge, 6),
        "net_edge": round(net_edge, 6),
        "expected_roi": round(expected_roi, 6),
        "fee_note": fee_note,
    }


def _normalize_the_odds_api_events(raw_events, observed_at):
    """Normalize The Odds API v4 /odds response into standard internal event/quote format."""
    events = []
    for ev in raw_events or []:
        home = ev.get("home_team")
        away = ev.get("away_team")
        ev_id = ev.get("id")
        if not ev_id or not home or not away:
            continue
        quotes = []
        for bm in ev.get("bookmakers") or []:
            bm_key = bm.get("key") or bm.get("title")
            last_update = bm.get("last_update")
            for mkt in bm.get("markets") or []:
                if mkt.get("key") != "h2h":
                    continue
                outcomes = {o.get("name"): o.get("price") for o in mkt.get("outcomes") or []}
                if home in outcomes and away in outcomes:
                    quotes.append({
                        "bookmaker": bm_key,
                        "source_at": last_update or mkt.get("last_update"),
                        "observed_at": observed_at,
                        "odds_a": outcomes[home],
                        "odds_b": outcomes[away],
                        "odds_format": "decimal",
                    })
        events.append({
            "event_id": str(ev_id),
            "sport_key": ev.get("sport_key"),
            "home_team": str(home),
            "away_team": str(away),
            "commence_time": ev.get("commence_time"),
            "quotes": quotes,
        })
    return events


def fetch_odds_events(fetch_fn, sport="upcoming", regions="us,eu", api_key=None, odds_file=None, now=None):
    """Load real external odds from --odds-file or The Odds API (never fabricates odds)."""
    now = time.time() if now is None else now
    if odds_file:
        path = Path(odds_file)
        if not path.is_file():
            return {"status": "odds_file_missing", "events": [], "source": str(path)}
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list) and data and "bookmakers" in data[0]:
            events = _normalize_the_odds_api_events(data, now)
        elif isinstance(data, list):
            events = data
        else:
            return {"status": "invalid_odds_file", "events": [], "source": str(path)}
        return {"status": "ok", "events": events, "source": f"file:{path.name}"}

    key = api_key if api_key is not None else os.environ.get("ODDS_API_KEY", "").strip()
    if not key:
        return {"status": "no_api_key", "events": [], "source": "the_odds_api"}

    query = urlencode({"regions": regions, "markets": "h2h", "oddsFormat": "decimal", "apiKey": key})
    url = f"{ODDS_API_BASE}/sports/{sport}/odds?{query}"
    raw = fetch_fn(url)
    events = _normalize_the_odds_api_events(raw, now)
    return {"status": "ok", "events": events, "source": f"the_odds_api:{sport}"}


def scan(j, api, markets, events, odds_source_status="ok", odds_source="unknown",
         notional=DEFAULT_NOTIONAL, fee_bps=DEFAULT_FEE_BPS,
         min_books=DEFAULT_MIN_BOOKS, max_odds_age=DEFAULT_MAX_ODDS_AGE,
         min_edge=DEFAULT_MIN_EDGE, max_spread=DEFAULT_MAX_SPREAD,
         max_start_diff_seconds=DEFAULT_START_WINDOW_SECONDS,
         clock=time.time):
    """Match Polymarket sports markets against external sportsbook quotes and log all diagnostics."""
    start = clock()
    scan_id = j.scan(start, start, {"status": "running", "odds_source": odds_source})
    counts = Counter()

    # Persist all incoming external odds snapshots (deduplicated).
    for ev in events:
        ev_id = ev.get("event_id")
        if not ev_id:
            continue
        for q in ev.get("quotes") or []:
            src_ts = epoch(q.get("source_at")) or start
            obs_ts = epoch(q.get("observed_at")) or start
            key = fingerprint({
                "event_id": ev_id, "bookmaker": q.get("bookmaker"),
                "source_at": src_ts, "odds_a": str(q.get("odds_a")), "odds_b": str(q.get("odds_b")),
            })
            if j.record_snapshot(ev_id, q.get("bookmaker", "unknown"), src_ts, obs_ts, key, q):
                counts["snapshots_inserted"] += 1

    if odds_source_status != "ok":
        summary = {
            "mode": "PAPER_SPORTS_ODDS_DIAGNOSTIC",
            "odds_source": odds_source,
            "odds_source_status": odds_source_status,
            "markets_scanned": len(markets),
            "events_loaded": len(events),
            "status_counts": {odds_source_status: 1},
            "counters": dict(counts),
        }
        j.update_scan(scan_id, clock(), summary)
        return summary

    status_counts = Counter()
    matched_items = []
    for m in markets:
        a = audit_market(m, start)
        cond_id = a.get("condition_id") or str(m.get("conditionId") or "unknown")
        if not a["pass"]:
            status_counts["MARKET_AUDIT_FAILED"] += 1
            j.record_signal(scan_id, cond_id, None, None, start, "MARKET_AUDIT_FAILED",
                            None, None, None, {"slug": m.get("slug"), "issues": a["issues"]})
            continue
        match = match_market_to_event(m, events, max_start_diff_seconds=max_start_diff_seconds)
        ev = match["event"]
        j.record_match(
            cond_id, ev["event_id"] if ev else None, start, match["status"], match["swapped"],
            {"slug": m.get("slug"), "reason": match["reason"]},
        )
        if match["status"] != "MATCHED":
            status_counts[match["status"]] += 1
            j.record_signal(scan_id, cond_id, None, None, start, match["status"],
                            None, None, None, {"slug": m.get("slug"), "reason": match["reason"]})
            continue
        cons = build_consensus(ev.get("quotes") or [], start, min_books=min_books, max_odds_age=max_odds_age)
        if cons["status"] != "OK":
            status_counts[cons["status"]] += 1
            j.record_signal(scan_id, cond_id, None, None, start, cons["status"],
                            None, None, None, {"slug": m.get("slug"), "event_id": ev["event_id"], "consensus": cons})
            continue
        matched_items.append((m, a, ev, match["swapped"], cons))

    # Fetch live order books in batches of <= 50 assets (matching PublicData limit).
    asset_list = [asset for _, a, _, _, _ in matched_items for asset in a["asset_ids"]]
    books = {}
    for i in range(0, len(asset_list), 50):
        batch = asset_list[i:i + 50]
        try:
            books.update(api.books(batch))
        except Exception as exc:
            counts[f"book_batch_error:{type(exc).__name__}"] += 1

    now = clock()
    for m, a, ev, swapped, cons in matched_items:
        # Consensus fair_prob_a corresponds to home_team; align with Polymarket outcome order.
        fair_probs = (
            (cons["fair_prob_b"], cons["fair_prob_a"])
            if swapped
            else (cons["fair_prob_a"], cons["fair_prob_b"])
        )
        for idx in (0, 1):
            asset = a["asset_ids"][idx]
            outcome = a["outcomes"][idx]
            raw_book = books.get(asset)
            if raw_book is None:
                res = {"status": "BOOK_ERROR", "reason": "missing order book",
                       "fair_prob": fair_probs[idx], "effective_entry": None, "net_edge": None}
            else:
                res = evaluate_executable_edge(
                    m, asset, a["condition_id"], raw_book, fair_probs[idx], now,
                    notional=notional, fee_bps=fee_bps, min_edge=min_edge, max_spread=max_spread,
                )
            status_counts[res["status"]] += 1
            j.record_signal(
                scan_id, a["condition_id"], asset, outcome, now, res["status"],
                res.get("fair_prob"), res.get("effective_entry"), res.get("net_edge"),
                {
                    "slug": m.get("slug"),
                    "event_id": ev["event_id"],
                    "swapped": swapped,
                    "book_count": cons["book_count"],
                    "dispersion": round(cons["dispersion"], 6),
                    "power_prob": round(cons["power_prob_a"] if (idx == 0) ^ swapped else 1.0 - cons["power_prob_a"], 6),
                    "shin_prob": round(cons["shin_prob_a"] if (idx == 0) ^ swapped else 1.0 - cons["shin_prob_a"], 6),
                    "eval": res,
                },
            )

    summary = {
        "mode": "PAPER_SPORTS_ODDS_DIAGNOSTIC",
        "odds_source": odds_source,
        "odds_source_status": odds_source_status,
        "markets_scanned": len(markets),
        "events_loaded": len(events),
        "matched_markets": len(matched_items),
        "status_counts": dict(status_counts),
        "counters": dict(counts),
    }
    j.update_scan(scan_id, clock(), summary)
    return summary


def report(j, top=20):
    """Report latest sports-odds scan diagnostics and top net-edge signals."""
    scan_count = j.db.execute("SELECT count(*) FROM sports_odds_scans").fetchone()[0]
    snapshot_count = j.db.execute("SELECT count(*) FROM odds_snapshots").fetchone()[0]
    match_counts = dict(j.db.execute("SELECT status, count(*) FROM market_matches GROUP BY status").fetchall())
    signal_counts = dict(j.db.execute("SELECT status, count(*) FROM edge_signals GROUP BY status").fetchall())
    last_scan_row = j.db.execute("SELECT summary FROM sports_odds_scans ORDER BY id DESC LIMIT 1").fetchone()
    last_scan = json.loads(last_scan_row["summary"]) if last_scan_row else None

    rows = j.db.execute(
        """
        SELECT * FROM edge_signals
        WHERE status='EDGE'
        ORDER BY net_edge DESC, observed_at DESC
        LIMIT ?
        """,
        (top,),
    ).fetchall()
    top_edges = []
    for r in rows:
        d = json.loads(r["data"])
        ev = d.get("eval") or {}
        top_edges.append({
            "slug": d.get("slug"),
            "condition_id": r["condition_id"],
            "outcome": r["outcome"],
            "fair_prob": r["fair_prob"],
            "effective_entry": r["effective_entry"],
            "net_edge": r["net_edge"],
            "expected_roi": ev.get("expected_roi"),
            "slippage": ev.get("slippage"),
            "book_count": d.get("book_count"),
            "dispersion": d.get("dispersion"),
            "observed_at": r["observed_at"],
        })

    return {
        "mode": "PAPER_SPORTS_ODDS_DIAGNOSTIC",
        "scan_count": scan_count,
        "odds_snapshots": snapshot_count,
        "match_counts": match_counts,
        "signal_counts": signal_counts,
        "last_scan": last_scan,
        "top_edges": top_edges,
        "note": (
            "Research-only external sportsbook comparison; not financial advice or a live trading account. "
            "All observations (NO_EDGE, STALE_ODDS, UNMATCHED, INSUFFICIENT_BOOKS, etc.) are logged to "
            "avoid selection bias. Positive modeled edge is diagnostic only and does not verify settlement "
            "rule equivalence across venues."
        ),
    }


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["run", "report"])
    p.add_argument("--db", default="sports-odds.sqlite3")
    p.add_argument("--limit", type=int, default=200)
    p.add_argument("--notional", type=str, default=str(DEFAULT_NOTIONAL))
    p.add_argument("--min-books", type=int, default=DEFAULT_MIN_BOOKS)
    p.add_argument("--max-odds-age", type=int, default=DEFAULT_MAX_ODDS_AGE)
    p.add_argument("--min-edge", type=float, default=DEFAULT_MIN_EDGE)
    p.add_argument("--fee-bps", type=str, default=str(DEFAULT_FEE_BPS))
    p.add_argument("--sport", default="upcoming")
    p.add_argument("--regions", default="us,eu")
    p.add_argument("--odds-file", default=None)
    p.add_argument("--top", type=int, default=20)
    p.add_argument("--interval", type=int, default=60)
    p.add_argument("--cycles", type=int)
    a = p.parse_args()
    if (
        not 1 <= a.limit <= 1000
        or not 1 <= a.min_books <= 20
        or not 5 <= a.max_odds_age <= 3600
        or not 0 <= a.min_edge <= 0.50
        or not 15 <= a.interval <= 3600
        or not 1 <= a.top <= 200
        or (a.cycles is not None and a.cycles <= 0)
    ):
        p.error("invalid sports odds configuration")
    notional = decimal(a.notional)
    fee_bps = decimal(a.fee_bps)
    if notional <= 0 or not (0 <= fee_bps <= 10000):
        p.error("invalid notional or fee bps")
    if a.action == "report" and not Path(a.db).is_file():
        p.error("no sports odds research database yet")

    with Journal(a.db) as j:
        if a.action == "report":
            print(json.dumps(report(j, top=a.top), indent=2))
            return
        from main import fetch, top_markets
        api = PublicData(fetch)
        n = 0
        while a.cycles is None or n < a.cycles:
            start = time.time()
            tick = time.monotonic()
            n += 1
            try:
                odds_res = fetch_odds_events(
                    fetch, sport=a.sport, regions=a.regions, odds_file=a.odds_file, now=start,
                )
                markets = top_markets(a.limit) if odds_res["status"] == "ok" else []
                r = scan(
                    j, api, markets, odds_res["events"],
                    odds_source_status=odds_res["status"],
                    odds_source=odds_res["source"],
                    notional=notional, fee_bps=fee_bps,
                    min_books=a.min_books, max_odds_age=a.max_odds_age,
                    min_edge=a.min_edge,
                )
            except Exception as exc:
                r = {"mode": "PAPER_SPORTS_ODDS_DIAGNOSTIC", "error": str(exc)}
                j.scan(start, time.time(), r)
            print(json.dumps(dict(r, cycle=n), separators=(",", ":")), flush=True)
            if a.cycles is not None and n >= a.cycles:
                break
            time.sleep(max(0, a.interval - (time.monotonic() - tick)))


if __name__ == "__main__":
    main()
