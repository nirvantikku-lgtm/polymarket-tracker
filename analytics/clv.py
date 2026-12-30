"""Fee-adjusted Closing Line Value (CLV) using strictly free/cached local snapshots."""

from __future__ import annotations

import json
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import quote

from analytics.stats import _valid_prob, cluster_bootstrap_ci, event_cluster_id, logit
from nba_feed import match as match_nba_game
from odds import devig
from research import epoch, levels
from sports_odds import NON_MONEYLINE_PATTERNS
from strategy_audit import _category

MAX_EXTERNAL_DISPERSION = 0.10
_QUALITY_RANK = {
    "close_60s": 4,
    "external_close_120s": 3,
    "proxy_5m": 2,
    "external_pre_start_cached": 1,
}


def _connect_ro(path: Path | str) -> sqlite3.Connection:
    resolved = Path(path).expanduser().resolve()
    if not resolved.is_file():
        raise FileNotFoundError(str(resolved))
    db = sqlite3.connect("file:" + quote(str(resolved), safe="/") + "?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def _has_table(db: sqlite3.Connection, name: str) -> bool:
    return (
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
        is not None
    )


def _is_full_game_moneyline(question: str | None) -> bool:
    text = (question or "").strip().lower()
    if not text or NON_MONEYLINE_PATTERNS.search(text):
        return False
    # Exclude partial-game / period / exact-score / first-to-score markets.
    for token in ("1h", "2h", "1q", "2q", "3q", "4q", "first half", "second half", "quarter", "score first", "both teams"):
        if token in text:
            return False
    return True


def compute_clv(
    close_prob: float,
    entry_mid: float | None = None,
    entry_effective: float | None = None,
) -> dict[str, Any]:
    """Compute gross/net probability-point CLV, symmetric log-odds CLV, and EV CLV.

    Never silently falls back from an invalid entry_effective to gross entry_mid.
    """
    cp = _valid_prob(close_prob)
    em = _valid_prob(entry_mid)
    ee = _valid_prob(entry_effective)
    eff_provided_invalid = entry_effective is not None and ee is None
    if cp is None:
        return {
            "clv_pts_gross": None,
            "clv_pts_net": None,
            "clv_logit": None,
            "clv_logit_basis": None,
            "clv_ev": None,
            "fee_drag_pts": None,
        }
    if ee is not None:
        ref: float | None = ee
        basis: str | None = "effective"
    elif not eff_provided_invalid and em is not None:
        ref = em
        basis = "mid"
    else:
        ref = None
        basis = None
    return {
        "clv_pts_gross": (cp - em) * 100.0 if em is not None else None,
        "clv_pts_net": (cp - ee) * 100.0 if ee is not None else None,
        "clv_logit": logit(cp) - logit(ref) if ref is not None else None,
        "clv_logit_basis": basis,
        "clv_ev": (cp / ee - 1.0) if ee is not None else None,
        "fee_drag_pts": (ee - em) * 100.0 if (ee is not None and em is not None) else None,
    }


def _close_quality(cutoff: float, quote_ts: float, *, external: bool = False) -> str:
    delta = cutoff - quote_ts
    if external:
        return "external_close_120s" if 0.0 <= delta <= 120.0 else "external_pre_start_cached"
    return "close_60s" if 0.0 <= delta <= 60.0 else "proxy_5m"


def _micro_or_mid(raw_book: Any) -> tuple[float | None, str]:
    if not isinstance(raw_book, dict):
        return None, "missing"
    try:
        # Polymarket REST /book returns bids ascending and asks descending; always
        # sort via research.levels so best bid/ask are at index 0.
        bids = levels(raw_book, "bids")
        asks = levels(raw_book, "asks")
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return None, "missing"
    if not bids or not asks:
        return None, "missing"
    bid_p, bid_q = float(bids[0][0]), float(bids[0][1])
    ask_p, ask_q = float(asks[0][0]), float(asks[0][1])
    if not (0.0 < bid_p < ask_p < 1.0) or bid_q <= 0 or ask_q <= 0:
        return None, "missing"
    micro = (ask_p * bid_q + bid_p * ask_q) / (bid_q + ask_q)
    if _valid_prob(micro) is not None:
        return micro, "polymarket_close_micro"
    return (bid_p + ask_p) / 2.0, "polymarket_close_mid"


def find_local_close(
    *,
    event_id: str,
    condition_id: str,
    asset_id: str,
    cutoff_at: float | None,
    target_outcome: str | None = None,
    outcomes: Sequence[str] = (),
    rules_hash: str | None = None,
    question: str | None = None,
    ledger_db: sqlite3.Connection | None = None,
    signal_id: str | None = None,
    nba_obs_path: Path | str | None = None,
    nba_feed_path: Path | str | None = None,
    window_seconds: float = 300.0,
) -> dict[str, Any] | None:
    """Resolve best available local/cached closing quote strictly < cutoff_at.

    Zero network or paid API calls. Never uses post-cutoff quotes.
    """
    if cutoff_at is None or isinstance(cutoff_at, bool) or not math.isfinite(cutoff_at):
        return None
    lower = cutoff_at - window_seconds

    # 1. Pre-event observation inside the ledger (within window and strictly pre-cutoff).
    if ledger_db is not None and signal_id and _has_table(ledger_db, "observations"):
        row = ledger_db.execute(
            """SELECT observed_at, mid, raw_book FROM observations
               WHERE signal_id=? AND horizon='pre_event'
               AND observed_at >= ? AND observed_at < ?
               ORDER BY observed_at DESC LIMIT 1""",
            (signal_id, lower, cutoff_at),
        ).fetchone()
        if row is not None:
            try:
                raw = json.loads(row["raw_book"] or "{}")
            except (TypeError, ValueError):
                raw = {}
            src = epoch(raw.get("timestamp")) if isinstance(raw, dict) else None
            obs_ts = float(row["observed_at"])
            quote_ts = src if src is not None else obs_ts
            if lower <= quote_ts < cutoff_at and quote_ts <= obs_ts:
                prob, source = _micro_or_mid(raw)
                if prob is None:
                    prob = _valid_prob(row["mid"])
                    source = "polymarket_close_mid"
                if prob is not None:
                    return {
                        "close_source": source,
                        "close_quality": _close_quality(cutoff_at, quote_ts),
                        "close_source_at": quote_ts,
                        "close_received_at": obs_ts,
                        "close_prob": prob,
                        "external_age_to_start_seconds": None,
                    }

    # 2. Free Polymarket CLOB history (requires exact non-empty rules_hash match).
    if rules_hash and nba_obs_path is not None and Path(nba_obs_path).is_file():
        with closing(_connect_ro(nba_obs_path)) as db:
            if _has_table(db, "history"):
                row = db.execute(
                    """SELECT source, received, bid, ask FROM history
                       WHERE event=? AND condition=? AND asset=? AND rules=? AND flags='[]'
                       AND source >= ? AND source < ? AND received >= source AND received < ?
                       ORDER BY source DESC LIMIT 1""",
                    (event_id, condition_id, asset_id, rules_hash, lower, cutoff_at, cutoff_at),
                ).fetchone()
                if row is not None:
                    try:
                        bid_p, ask_p = float(row["bid"]), float(row["ask"])
                    except (TypeError, ValueError):
                        bid_p = ask_p = -1.0
                    if 0.0 < bid_p < ask_p < 1.0:
                        mid = (bid_p + ask_p) / 2.0
                        prob = _valid_prob(mid)
                        if prob is not None:
                            return {
                                "close_source": "polymarket_close_mid",
                                "close_quality": _close_quality(cutoff_at, float(row["source"])),
                                "close_source_at": float(row["source"]),
                                "close_received_at": float(row["received"]),
                                "close_prob": prob,
                                "external_age_to_start_seconds": None,
                            }

    # 3. Local ledger books (scan multiple recent rows; require valid source timestamp).
    if ledger_db is not None and _has_table(ledger_db, "books"):
        candidates = ledger_db.execute(
            """SELECT received_at, raw_book FROM books
               WHERE asset_id=? AND condition_id=? AND received_at >= ? AND received_at < ?
               ORDER BY received_at DESC LIMIT 20""",
            (asset_id, condition_id, lower, cutoff_at),
        ).fetchall()
        for row in candidates:
            try:
                raw = json.loads(row["raw_book"] or "{}")
            except (TypeError, ValueError):
                continue
            if not isinstance(raw, dict):
                continue
            src = epoch(raw.get("timestamp"))
            if src is None or not (lower <= src < cutoff_at) or src > float(row["received_at"]):
                continue
            prob, source = _micro_or_mid(raw)
            if prob is not None:
                return {
                    "close_source": source,
                    "close_quality": _close_quality(cutoff_at, src),
                    "close_source_at": src,
                    "close_received_at": float(row["received_at"]),
                    "close_prob": prob,
                    "external_age_to_start_seconds": None,
                }

    if ledger_db is not None and _has_table(ledger_db, "stream_samples"):
        row = ledger_db.execute(
            """SELECT source_at, received_at, midpoint, microprice FROM stream_samples
               WHERE asset_id=? AND condition_id=? AND source_at >= ? AND source_at < ?
               AND received_at >= source_at AND received_at < ?
               ORDER BY source_at DESC LIMIT 1""",
            (asset_id, condition_id, lower, cutoff_at, cutoff_at),
        ).fetchone()
        if row is not None:
            prob = _valid_prob(row["microprice"])
            source = "polymarket_close_micro"
            if prob is None:
                prob = _valid_prob(row["midpoint"])
                source = "polymarket_close_mid"
            if prob is not None:
                return {
                    "close_source": source,
                    "close_quality": _close_quality(cutoff_at, float(row["source_at"])),
                    "close_source_at": float(row["source_at"]),
                    "close_received_at": float(row["received_at"]),
                    "close_prob": prob,
                    "external_age_to_start_seconds": None,
                }

    # 4. Cached Odds API snapshots (strictly read-only, ZERO network calls, outcome-aligned).
    if (
        nba_feed_path is not None
        and len(outcomes) == 2
        and target_outcome is not None
        and target_outcome in outcomes
        and (question is None or _is_full_game_moneyline(question))
        and Path(nba_feed_path).is_file()
    ):
        return _cached_external_close(
            nba_feed_path, outcomes, target_outcome, cutoff_at
        )
    return None


def _cached_external_close(
    nba_feed_path: Path | str,
    outcomes: Sequence[str],
    target_outcome: str,
    cutoff_at: float,
    max_lookback_seconds: float = 7200.0,
) -> dict[str, Any] | None:
    if len(outcomes) != 2 or target_outcome not in outcomes:
        return None
    # Align outcome order so matched team_a is ALWAYS the target_outcome.
    ordered = (
        [outcomes[0], outcomes[1]]
        if target_outcome == outcomes[0]
        else [outcomes[1], outcomes[0]]
    )
    best: dict[str, Any] | None = None
    with closing(_connect_ro(nba_feed_path)) as db:
        if not _has_table(db, "calls"):
            return None
        for row in db.execute(
            "SELECT at, games FROM calls WHERE games IS NOT NULL ORDER BY at DESC"
        ):
            call_at = float(row["at"])
            if call_at >= cutoff_at or cutoff_at - call_at > max_lookback_seconds:
                continue
            try:
                games = json.loads(row["games"])
            except (TypeError, ValueError):
                continue
            if not isinstance(games, list):
                continue
            pair = match_nba_game(ordered, cutoff_at, games)
            if not pair:
                continue
            game, team_a, team_b = pair
            latest_by_book: dict[str, tuple[float, float]] = {}
            for bm in game.get("bookmakers", []):
                book_key = str(bm.get("key") or "").strip().lower()
                if not book_key:
                    continue
                for market in bm.get("markets", []):
                    if market.get("key") != "h2h":
                        continue
                    oc = market.get("outcomes", [])
                    if len(oc) != 2:
                        continue
                    prices = {o.get("name"): o.get("price") for o in oc}
                    stamp = epoch(market.get("last_update") or bm.get("last_update"))
                    if (
                        set(prices) != {team_a, team_b}
                        or stamp is None
                        or not (stamp <= call_at and 0.0 < cutoff_at - stamp <= max_lookback_seconds)
                    ):
                        continue
                    try:
                        p_a = devig(prices[team_a], prices[team_b])["power"]
                    except (ValueError, TypeError, ArithmeticError):
                        continue
                    prev = latest_by_book.get(book_key)
                    if prev is None or stamp > prev[0]:
                        latest_by_book[book_key] = (stamp, p_a)
            if len(latest_by_book) < 3:
                continue
            stamps = [v[0] for v in latest_by_book.values()]
            probs = sorted(v[1] for v in latest_by_book.values())
            if probs[-1] - probs[0] > MAX_EXTERNAL_DISPERSION:
                continue
            mid_idx = len(probs) // 2
            med = probs[mid_idx] if len(probs) % 2 else (probs[mid_idx - 1] + probs[mid_idx]) / 2.0
            latest_src = max(stamps)
            age = cutoff_at - latest_src
            cand = {
                "close_source": "external_devig_close",
                "close_quality": _close_quality(cutoff_at, latest_src, external=True),
                "close_source_at": latest_src,
                "close_received_at": call_at,
                "close_prob": med,
                "external_age_to_start_seconds": age,
                "books_used": len(probs),
            }
            if best is None or cand["close_source_at"] > best["close_source_at"]:
                best = cand
    return best


def collect_ledger_clv(
    ledger_path: Path | str,
    *,
    source_db_label: str,
    nba_obs_path: Path | str | None = None,
    nba_feed_path: Path | str | None = None,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """Extract read-only fee-adjusted CLV rows for filled signals in a paper/lab ledger."""
    ts_now = time.time() if now is None else now
    results: list[dict[str, Any]] = []
    with closing(_connect_ro(ledger_path)) as db:
        if not _has_table(db, "signals"):
            return []
        for raw in db.execute(
            "SELECT * FROM signals WHERE fill IS NOT NULL AND legacy=0 ORDER BY observed_at, id"
        ):
            r = dict(raw)
            fill = json.loads(r["fill"] or "{}")
            payload = json.loads(r["payload"] or "{}")
            pick = payload.get("pick") or {}
            audit = payload.get("audit") or {}
            shares = float(fill.get("shares") or 0.0)
            cost = float(fill.get("total_cost") or 0.0)
            eff = _valid_prob(cost / shares) if shares > 0 and cost > 0 else None
            # Prefer fill-time midpoint so fee_drag_pts measures fees/spread rather than
            # pre-latency drift from the earlier signal midpoint.
            fill_mid = _valid_prob((fill.get("book_features") or {}).get("mid"))
            signal_mid = _valid_prob(r.get("baseline") or pick.get("entry_price"))
            entry_mid = fill_mid if fill_mid is not None else signal_mid
            cutoff = r.get("cutoff")
            cutoff_f = float(cutoff) if cutoff is not None else None
            close = find_local_close(
                event_id=str(r.get("event_id") or ""),
                condition_id=str(r.get("condition_id") or ""),
                asset_id=str(r.get("asset_id") or ""),
                cutoff_at=cutoff_f,
                target_outcome=r.get("outcome"),
                outcomes=audit.get("outcomes") or [],
                rules_hash=audit.get("rules_hash"),
                question=pick.get("question"),
                ledger_db=db,
                signal_id=r["id"],
                nba_obs_path=nba_obs_path,
                nba_feed_path=nba_feed_path,
            )
            if close is None:
                continue
            metrics = compute_clv(close["close_prob"], entry_mid=entry_mid, entry_effective=eff)
            raw_y = r["payout"] if r["status"] == "settled" else None
            payout = (
                float(raw_y)
                if raw_y is not None and not isinstance(raw_y, bool)
                else None
            )
            cat = _category(pick)
            cluster_id = event_cluster_id(
                {
                    "event_id": r.get("event_id"),
                    "category": cat,
                    "cutoff_at": cutoff_f,
                    "observed_at": float(r["observed_at"]),
                }
            )
            results.append(
                {
                    "source_db": source_db_label,
                    "record_key": r["id"],
                    "event_id": str(r.get("event_id") or ""),
                    "condition_id": str(r.get("condition_id") or ""),
                    "asset_id": str(r.get("asset_id") or ""),
                    "outcome": str(r.get("outcome") or ""),
                    "cluster_id": cluster_id,
                    "cutoff_at": cutoff_f,
                    "observed_at": float(r["observed_at"]),
                    "close_source": close["close_source"],
                    "close_quality": close["close_quality"],
                    "close_source_at": close["close_source_at"],
                    "close_prob": close["close_prob"],
                    "external_age_to_start_seconds": close["external_age_to_start_seconds"],
                    "entry_mid": entry_mid,
                    "entry_effective": eff,
                    **metrics,
                    "payout": payout,
                    "recorded_at": ts_now,
                    "details": {
                        "strategy": r.get("model_version"),
                        "category": cat,
                        "signal_mid": signal_mid,
                        "entry_mid_basis": "fill_mid" if fill_mid is not None else "signal_mid",
                        "clv_logit_basis": metrics["clv_logit_basis"],
                        "books_used": close.get("books_used"),
                        "fee_model": fill.get("fee_model"),
                    },
                }
            )
    return results


def close_calibration_residual(
    clv_rows: Sequence[dict[str, Any]],
    *,
    draws: int = 2000,
    seed: int = 20261230,
) -> dict[str, Any]:
    """Check E[y - p_close] on resolved binary CLV rows, deduplicated by event_id."""
    by_event: dict[str, dict[str, Any]] = {}
    for r in clv_rows:
        y = r.get("payout")
        if isinstance(y, bool) or y not in (0.0, 1.0):
            continue
        if _valid_prob(r.get("close_prob")) is None or not r.get("event_id"):
            continue
        ev = str(r["event_id"])
        rank = (_QUALITY_RANK.get(str(r.get("close_quality")), 0), float(r.get("close_source_at") or 0.0))
        prev = by_event.get(ev)
        if prev is None:
            by_event[ev] = r
        else:
            prev_rank = (
                _QUALITY_RANK.get(str(prev.get("close_quality")), 0),
                float(prev.get("close_source_at") or 0.0),
            )
            if rank > prev_rank:
                by_event[ev] = r
    usable = list(by_event.values())
    if not usable:
        return {"n": 0, "mean_residual": None, "ci95": None, "n_clusters": 0, "unbiased_warning": None}
    residuals = [float(r["payout"]) - float(r["close_prob"]) for r in usable]
    ci = cluster_bootstrap_ci(usable, residuals, cluster_fn=event_cluster_id, draws=draws, seed=seed)
    bounds = ci["ci95"]
    biased = bool(bounds and (bounds[0] > 0.0 or bounds[1] < 0.0))
    return {
        "n": len(usable),
        "mean_residual": sum(residuals) / len(residuals),
        "ci95": bounds,
        "n_clusters": ci["n_clusters"],
        "warning": ci["warning"],
        "unbiased_warning": "closing reference shows nonzero residual bias" if biased else None,
    }
