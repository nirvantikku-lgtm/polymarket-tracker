"""One-shot paper valuation. Run docker compose exec -T lab python -B - < marks.py"""
import json
import sqlite3
import ssl
import socket
import time
import urllib.error
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path

from lab_profiles import PROFILES
from research import PublicData, decimal, epoch, iso, liquidation, validate_book

RETRY_DELAYS_SECONDS = (1, 2, 4)
MAX_BOOK_BATCH_ATTEMPTS = len(RETRY_DELAYS_SECONDS) + 1


def _safe_fetch_error(exc):
    """Return concise transport diagnosis without URLs, headers, or credentials."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"HTTP {exc.code}"
    if isinstance(exc, ssl.SSLError):
        return "TLS verification/handshake failure"
    if isinstance(exc, socket.gaierror):
        return "DNS resolution failure"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "connection timeout"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, ssl.SSLError): return "TLS verification/handshake failure"
        if isinstance(reason, socket.gaierror): return "DNS resolution failure"
        if isinstance(reason, (TimeoutError, socket.timeout)): return "connection timeout"
        return "network connection failure"
    return f"request failed ({type(exc).__name__})"


def fetch_books_bounded(api, assets, *, sleep=time.sleep, delays=RETRY_DELAYS_SECONDS):
    """Fetch public order books in bounded batches with finite 1/2/4 backoff."""
    books, errors, calls = {}, {}, 0
    unique = list(dict.fromkeys(str(a) for a in assets))
    for offset in range(0, len(unique), 50):
        batch = unique[offset:offset+50]
        last_error = None
        for attempt in range(len(delays)+1):
            calls += 1
            try:
                response = api.books(batch)
                if not isinstance(response, dict):
                    raise ValueError("unexpected public books response")
                books.update({str(k): v for k,v in response.items() if str(k) in batch})
                missing = [asset for asset in batch if asset not in books]
                if not missing:
                    last_error = None
                    break
                last_error = "book missing from public response"
            except Exception as exc:
                last_error = _safe_fetch_error(exc)
            if attempt < len(delays):
                sleep(delays[attempt])
        if last_error:
            for asset in batch:
                if asset not in books:
                    errors[asset] = last_error
    return books, errors, calls


def snapshot(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        start = decimal(db.execute("SELECT initial_cash FROM account WHERE id=1").fetchone()[0])
        rows = db.execute("""SELECT event_id, asset_id, condition_id, outcome, fill, fee_rate,
                             payout, status FROM signals WHERE fill IS NOT NULL""").fetchall()
        return start, rows


def check(book, row, now):
    if not isinstance(book, dict):
        raise ValueError("missing book")
    validate_book(book, row["asset_id"], row["condition_id"], now)
    if epoch(book["timestamp"]) > now:
        raise ValueError("future timestamp")
    fill = json.loads(row["fill"])
    value = liquidation(book, fill["shares"], fill.get("fee_model", row["fee_rate"]))
    if value is None:
        raise ValueError("insufficient bid depth")
    return value


def portfolio(start, rows, books, now, errors):
    realized = cost = proceeds = D(0)
    positions = []
    settled = 0
    for row in rows:
        fill = json.loads(row["fill"])
        paid = decimal(fill["total_cost"])
        if row["status"] == "settled":
            realized += decimal(fill["shares"]) * decimal(row["payout"]) - paid
            settled += 1
            continue
        if row["status"] != "filled" or row["payout"] is not None:
            raise ValueError("inconsistent fill")
        asset = row["asset_id"]
        book = books.get(asset)
        ts = epoch(book.get("timestamp")) if isinstance(book, dict) else None
        pos = dict(event=row["event_id"], asset=asset, outcome=row["outcome"], cost=paid,
                   age_seconds=round(now-ts, 2) if ts else None)
        try:
            value = check(book, row, now)
            pos.update(exit_value=value, unrealized=value-paid)
            cost += paid
            proceeds += value
        except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError) as exc:
            pos["missing"] = errors.get(asset, str(exc))
        positions.append(pos)
    missing = [p for p in positions if "missing" in p]
    unpriced = sum((p["cost"] for p in missing), D(0))
    cash = start + realized - cost - unpriced
    equity = None if missing else cash + proceeds
    return dict(start=start, cash=cash, settled=settled, realized=realized,
                open=len(positions), marked=len(positions)-len(missing),
                priced_only_unrealized=proceeds-cost, unpriced_cost=unpriced,
                equity=equity, total_roi_pct=(equity/start-1)*100 if not missing else None,
                positions=positions)


def report(root, api, clock=time.time, sleep=time.sleep):
    paths = {"paper": root / "paper.sqlite3"}
    paths.update({n: root / "lab" / f"lab-{n}.sqlite3" for n in PROFILES})
    accounts, results, assets, books, errors = {}, {}, {}, {}, {}
    for name, path in paths.items():
        try:
            accounts[name] = snapshot(path)
        except (sqlite3.Error, TypeError, ValueError) as exc:
            results[name] = {"unavailable": type(exc).__name__}
            continue
        for row in accounts[name][1]:
            if row["status"] == "filled":
                assets.setdefault(row["asset_id"], []).append(row)
    api_calls = 0
    for attempt in range(2):
        needed = []
        now = clock()
        for asset, rows in assets.items():
            try:
                for row in rows:
                    check(books.get(asset), row, now)
            except (ValueError, KeyError, TypeError, AttributeError, ArithmeticError):
                needed.append(asset)
        if not needed:
            break
        if attempt:
            sleep(1)
        fetched, fetch_errors, calls = fetch_books_bounded(api, needed, sleep=sleep)
        api_calls += calls
        for asset in needed:
            errors.pop(asset, None)
            if asset in fetched:
                books[asset] = fetched[asset]
            elif asset in fetch_errors:
                errors[asset] = fetch_errors[asset]
    now = clock()
    for name, (start, rows) in accounts.items():
        try:
            results[name] = portfolio(start, rows, books, now, errors)
        except (ValueError, TypeError, KeyError, ArithmeticError) as exc:
            results[name] = {"unavailable": type(exc).__name__}
    return dict(as_of=iso(now), mode="paper only, estimated bid exits using entry fee model",
                public_book_batch_requests=api_calls,
                transport_note="TLS certificate verification remains enabled; missing marks are never estimated.",
                portfolios=results)


if __name__ == "__main__":
    from main import fetch
    print(json.dumps(report(Path("/data"), PublicData(fetch)), default=str, indent=2))
