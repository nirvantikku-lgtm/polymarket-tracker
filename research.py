"""Read-only v0.4 research primitives. No credentials or order submission."""
import hashlib
import json
import math
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from urllib.parse import urlencode

D = Decimal
CLOB = "https://clob.polymarket.com"
DATA = "https://data-api.polymarket.com"
MODEL_VERSION = "v0.3-heuristic-uncalibrated"
HORIZONS = {"1m": (60, 30), "5m": (300, 60), "1h": (3600, 300), "24h": (86400, 1800)}
SHARE_STEP = D("0.01")


def decimal(value):
    try:
        val = D(str(value))
        if val.is_finite():
            return val
    except (InvalidOperation, ValueError, TypeError):
        pass
    raise ValueError("missing or nonfinite number")


def json_list(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return []
    return value if isinstance(value, list) else []


def epoch(value):
    """Normalize seconds, millisecond timestamps, and ISO UTC values."""
    if value is None:
        return None
    try:
        n = float(value)
        if not math.isfinite(n) or n <= 0:
            return None
        return n / 1000 if n > 1e11 else n
    except (ValueError, TypeError):
        try:
            dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            return dt.timestamp() if dt.tzinfo else None
        except (ValueError, OverflowError):
            return None


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def canonical(data):
    return json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)


def fingerprint(data):
    return hashlib.sha256(canonical(data).encode()).hexdigest()


def market_identity(m):
    outcomes = json_list(m.get("outcomes"))
    # Protocol V2 position IDs differ from v1 CTF token IDs.
    ids = json_list(m.get("positionIds") if m.get("version") == "v2" else m.get("clobTokenIds"))
    if not m.get("conditionId") or len(outcomes) != 2 or len(ids) != 2:
        raise ValueError("missing or non-binary condition/outcome mapping")
    if any(not isinstance(x, str) or not x.strip() for x in outcomes) or len(set(outcomes)) != 2:
        raise ValueError("invalid outcome labels")
    if any(x is None or not str(x).strip() for x in ids) or len(set(map(str, ids))) != 2:
        raise ValueError("invalid asset IDs")
    return str(m["conditionId"]), outcomes, list(map(str, ids))


def rules_snapshot(m):
    events = m.get("events") or []
    event = events[0] if isinstance(events, list) and events and isinstance(events[0], dict) else {}
    rules = {"description": m.get("description") or event.get("description"),
             "source": m.get("resolutionSource") or event.get("resolutionSource")}
    return rules


def audit_market(m, now=None):
    now = time.time() if now is None else now
    issues = []
    try:
        condition, outcomes, ids = market_identity(m)
    except ValueError as exc:
        condition, outcomes, ids = m.get("conditionId"), [], []
        issues.append(str(exc))
    rules = rules_snapshot(m)
    if not isinstance(rules["description"], str) or not rules["description"].strip():
        issues.append("missing resolution description")
    if not rules["source"]:
        issues.append("missing resolution source")
    if m.get("active") is not True or m.get("closed") is not False or m.get("archived") is True:
        issues.append("market not confirmed active/open")
    if m.get("acceptingOrders") is False or m.get("enableOrderBook") is False:
        issues.append("orders unavailable")
    age = epoch(m.get("updatedAt"))
    if age is None or not 0 <= now-age <= 21600:
        issues.append("metadata stale or timestamp missing")
    try:
        prices = [decimal(x) for x in json_list(m.get("outcomePrices"))]
        if len(prices) != 2 or any(x < 0 or x > 1 for x in prices):
            raise ValueError()
    except ValueError:
        issues.append("invalid outcome prices")
    events = m.get("events") or []
    event = events[0] if isinstance(events, list) and events and isinstance(events[0], dict) else {}
    event_id = event.get("id") or m.get("eventId") or m.get("event_id")
    if not event_id: issues.append("missing underlying event identity")
    return {"slug": m.get("slug"), "condition_id": condition, "event_id": str(event_id) if event_id else None,
            "outcomes": outcomes, "asset_ids": ids, "rules": rules,
            "rules_hash": fingerprint(rules), "issues": issues, "pass": not issues,
            "note": "Field audit only; does not establish rules clarity or exhaustive market coverage."}


def grid_price(value, tick, rounding=ROUND_HALF_UP):
    value, tick = decimal(value), decimal(tick)
    if not 0 < tick < D("0.5"):
        raise ValueError("invalid tick size")
    snapped = (value / tick).to_integral_value(rounding=rounding) * tick
    return max(tick, min(D("1")-tick, snapped))


def levels(book, side):
    rows = []
    if not isinstance(book.get(side), list):
        raise ValueError("missing book levels")
    for item in book[side]:
        p, q = decimal(item.get("price")), decimal(item.get("size"))
        if not 0 < p < 1 or q <= 0:
            raise ValueError("invalid order book level")
        rows.append((p, q))
    return sorted(rows, reverse=side == "bids")


def validate_book(book, asset, condition, received_at, max_age=30):
    if str(book.get("asset_id")) != str(asset) or str(book.get("market")).lower() != str(condition).lower():
        raise ValueError("order-book identity mismatch")
    ts = epoch(book.get("timestamp"))
    if ts is None or not -2 <= received_at-ts <= max_age:
        raise ValueError("stale or missing order-book timestamp")
    bids, asks = levels(book, "bids"), levels(book, "asks")
    if not asks or not bids or bids[0][0] >= asks[0][0]:
        raise ValueError("empty or crossed book")
    return bids, asks


def fee_assumption(market, override_bps=None):
    """Read the market's documented taker curve; never guess absent parameters."""
    if override_bps is not None:
        bps=decimal(override_bps)
        if not 0<=bps<=10000: raise ValueError("fee bps must be between 0 and 10000")
        return {"kind":"flat","rate":str(bps/10000)}, "user-specified flat notional fee assumption"
    if market.get("feesEnabled") is False:
        return {"kind":"flat","rate":"0"}, "market metadata explicitly reports fees disabled"
    schedule=market.get("feeSchedule")
    if market.get("feesEnabled") is True and isinstance(schedule,dict):
        try:
            rate=decimal(schedule["rate"])
            if not 0<=rate<=1 or decimal(schedule["exponent"])!=1 or schedule.get("takerOnly") is not True:
                raise ValueError("unsupported fee curve")
            return {"kind":"curve","rate":str(rate)}, "Gamma feeSchedule / documented taker fee curve"
        except (KeyError,ValueError,TypeError):
            pass
    raise ValueError("fee schedule not verified: supply --fee-bps for a labeled simulation assumption")


def fee_unit(price,model):
    """USD fee per share; curve is C*rate*p*(1-p), exponent 1 only."""
    if isinstance(model,dict):
        rate=decimal(model["rate"]); kind=model["kind"]
    else:
        rate=decimal(model); kind="flat"
    if not 0<=rate<=1: raise ValueError("invalid fee rate")
    if kind=="curve": return rate*price*(1-price)
    if kind=="flat": return rate*price
    raise ValueError("unknown fee model")


def fee_amount(price,quantity,model):
    fee=quantity*fee_unit(price,model)
    if isinstance(model,dict) and model["kind"]=="curve":
        # Orders at an aggregated level may represent multiple actual matches.
        return fee.quantize(D(".00001"),rounding=ROUND_HALF_UP)
    return fee


def book_features(bids,asks):
    bid,ask=bids[0][0],asks[0][0]
    bid_qty=sum(q for p,q in bids if p>=bid-D(".02"))
    ask_qty=sum(q for p,q in asks if p<=ask+D(".02"))
    total=bid_qty+ask_qty
    micro=(ask*bids[0][1]+bid*asks[0][1])/(bids[0][1]+asks[0][1])
    return {"bid":str(bid),"ask":str(ask),"spread":str(ask-bid),"mid":str((bid+ask)/2),
            "microprice":str(micro),"depth_2pt_bid_shares":str(bid_qty),
            "depth_2pt_ask_shares":str(ask_qty),"depth_imbalance":str((bid_qty-ask_qty)/total)}


def simulate_buy(book, budget, fee_rate, limit_price, min_notional=0, min_shares=0):
    """Consume displayed asks after latency; never assume a midpoint fill."""
    remaining, limit = decimal(budget), decimal(limit_price)
    if remaining <= 0 or not 0 < limit < 1:
        raise ValueError("invalid fill constraints")
    shares = notional = fees = D(0)
    fills = []
    for p,q in levels(book, "asks"):
        if p > limit: break
        qty = min(q, remaining / (p+fee_unit(p,fee_rate))).quantize(SHARE_STEP, rounding=ROUND_DOWN)
        while qty>0 and p*qty+fee_amount(p,qty,fee_rate)>remaining:
            qty-=SHARE_STEP
        if qty <= 0: continue
        cost, fee = p*qty, fee_amount(p,qty,fee_rate)
        shares += qty; notional += cost; fees += fee
        remaining -= cost+fee
        fills.append({"price": str(p), "shares": str(qty),"fee":str(fee)})
    if not shares or notional < decimal(min_notional) or shares < decimal(min_shares):
        raise ValueError("no executable paper fill within price/depth/minimum order limits")
    return {"shares": str(shares), "notional": str(notional), "fees": str(fees),
            "total_cost": str(notional+fees), "average_price": str(notional/shares),
            "unspent_budget": str(remaining), "levels": fills}


def liquidation(book, shares, rate):
    qty=decimal(shares); remain,proceeds=qty,D(0)
    for p,q in levels(book,"bids"):
        take=min(remain,q)
        proceeds+=p*take-fee_amount(p,take,rate)
        remain-=take
        if remain<=0: return proceeds
    return None


class PublicData:
    """Public market-data adapter. POST /books is read-only batch retrieval."""
    def __init__(self, fetch):
        self.fetch = fetch

    def book(self, asset):
        return self.fetch(CLOB+"/book?"+urlencode({"token_id":asset}))

    def books(self,assets):
        if not assets: return {}
        if len(assets)>50: raise ValueError("batch limited to 50 public books")
        response=self.fetch(CLOB+"/books",headers={"Content-Type":"application/json"},
            data=canonical([{"token_id":asset} for asset in assets]).encode(),method="POST")
        if not isinstance(response,list): raise ValueError("unexpected batch book response")
        result={}
        for b in response:
            key=str(b.get("asset_id"))
            if key in result: raise ValueError("duplicate asset in book response")
            if key in assets: result[key]=b
        return result

    def final_payout(self, asset, condition, outcome):
        return self.final_payouts([(asset,condition,outcome)]).get(str(asset))

    def final_payouts(self, tokens):
        if not tokens: return {}
        if len(tokens)>50: raise ValueError("maximum 50 token references per request")
        resp=self.fetch(DATA+"/v2/tokens?"+urlencode({"token_id":",".join(str(t[0]) for t in tokens)}))
        if not isinstance(resp,dict) or not isinstance(resp.get("data"),list):
            raise ValueError("unexpected token reference response")
        rows=resp["data"]
        return {str(asset):self._verified_payout(rows,asset,condition,outcome) for asset,condition,outcome in tokens}

    @staticmethod
    def _verified_payout(rows,asset,condition,outcome):
        matches = [r for r in rows if str(r.get("token_id")) == str(asset)
                   and str(r.get("condition_id")).lower() == str(condition).lower()
                   and r.get("outcome") == outcome]
        if len(matches) != 1 or matches[0].get("resolved") is not True:
            return None
        payout = matches[0].get("final_price")
        if payout is None:
            return None
        val = decimal(payout)
        if not 0 <= val <= 1:
            raise ValueError("invalid final payout")
        return {"payout":str(val), "source":"Data API v2 token reference", "raw":matches[0]}

    def wallet_history(self, wallet, limit):
        rows, seen, cursors = [], set(), set()
        cursor = None
        pages = 0
        while len(rows)<limit and pages<100:
            pages += 1
            args = {"user":wallet,"limit":min(1000,limit-len(rows)),"full_history":"true"}
            if cursor:
                args["cursor"] = cursor
            page = self.fetch(DATA+"/v2/trades?"+urlencode(args))
            if not isinstance(page, dict) or not isinstance(page.get("data"),list):
                raise ValueError("unexpected trades response")
            for trade in page["data"]:
                # Hash all stable trade identifiers; tx hash alone can contain many fills.
                key = trade_key(trade)
                if key not in seen:
                    seen.add(key)
                    rows.append(trade)
            pagination = page.get("pagination") or {}
            cursor = pagination.get("next_cursor")
            if not cursor:
                return rows[:limit], True
            if cursor in cursors:
                raise ValueError("repeated wallet pagination cursor")
            cursors.add(cursor)
        return rows[:limit], False


def trade_key(t):
    return str(t.get("id") or fingerprint({k:t.get(k) for k in (
        "transaction_hash","log_index","proxy_wallet","token_id","condition_id",
        "timestamp","side","price","size")}))


def wallet_exposure(trades, categorize, threshold=5000):
    """Trade-only observable net shares, not full wallet positions or P&L."""
    positions, crossings, seen = {}, [], set()
    total = 0
    for t in sorted(trades,key=lambda x:epoch(x.get("timestamp")) or 0):
        key=trade_key(t)
        if key in seen:
            continue
        seen.add(key)
        wallet, asset, condition = t.get("proxy_wallet"), t.get("token_id"), t.get("condition_id")
        if not wallet or not asset or not condition or not epoch(t.get("timestamp")):
            continue
        side=str(t.get("side","")).upper()
        if side not in ("BUY","SELL"):
            continue
        try:
            q,p = decimal(t.get("size")),decimal(t.get("price"))
            if q<=0 or not 0<p<1: continue
        except ValueError:
            continue
        cat=categorize((t.get("title") or "")+" "+(t.get("event_slug") or ""))
        k=(wallet,condition,asset)
        rec=positions.setdefault(k,{"wallet":wallet,"condition_id":condition,"asset_id":asset,
            "category":cat,"net_shares":D(0),"buy_usd":D(0),"sell_usd":D(0),"crossed":False})
        rec["net_shares"] += q if side=="BUY" else -q
        rec["buy_usd" if side=="BUY" else "sell_usd"] += p*q
        total += 1
        observed_value = max(D(0),rec["net_shares"])*p
        if side=="BUY" and observed_value>=decimal(threshold) and not rec["crossed"]:
            rec["crossed"]=True
            crossings.append({"wallet":wallet,"condition_id":condition,"asset_id":asset,
                 "event_slug":t.get("event_slug"),"category":cat,"timestamp":t["timestamp"],
                 "trigger_price":str(p),"observed_net_shares":str(rec["net_shares"]),
                 "observed_net_value":str(observed_value)})
    return {"positions":[{k:str(v) if isinstance(v,D) else v for k,v in r.items()} for r in positions.values()],
            "accumulation_events":crossings,"unique_valid_trades":total,
            "note":"Observable trade-only exposure in this sample; transfers and pre-sample inventory not inferred. No P&L or skill claim."}
