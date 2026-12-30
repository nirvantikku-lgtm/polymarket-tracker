"""Public WebSocket book capture and paired short-horizon shadow research.

No authentication, no order endpoints, no changes to paper capital. A full
snapshot with a known per-asset epoch and sequence is required before deltas
are trusted. Unverified streams cannot contribute to these measurements.
"""
import bisect
import json
import math
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from research import canonical, decimal, epoch, levels, book_features

URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
STREAM_SCHEMA = """
CREATE TABLE IF NOT EXISTS stream_runs (
 id INTEGER PRIMARY KEY, started_at REAL NOT NULL, ended_at REAL,
 status TEXT NOT NULL, requested_assets INTEGER NOT NULL, details TEXT
);
CREATE TABLE IF NOT EXISTS stream_samples (
 id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES stream_runs(id),
 event_id TEXT NOT NULL, condition_id TEXT NOT NULL, asset_id TEXT NOT NULL,
 sampled_at REAL NOT NULL, received_at REAL NOT NULL, source_at REAL NOT NULL,
 publisher_epoch TEXT NOT NULL, seq INTEGER NOT NULL, segment INTEGER NOT NULL,
 bid REAL NOT NULL, ask REAL NOT NULL, midpoint REAL NOT NULL,
 microprice REAL NOT NULL, imbalance REAL NOT NULL, raw_book TEXT NOT NULL,
 UNIQUE(run_id,asset_id,publisher_epoch,seq)
);
CREATE INDEX IF NOT EXISTS stream_asset_time ON stream_samples(run_id,asset_id,sampled_at);
"""


@dataclass
class Book:
    condition: str
    bids: dict = field(default_factory=dict)
    asks: dict = field(default_factory=dict)
    publisher_epoch: str = ""
    seq: int = -1
    source_at: float = 0
    received_at: float = 0
    valid: bool = False
    terminal: bool = False
    segment: int = 0


def sequence(value):
    if isinstance(value,bool) or not isinstance(value,int) or value<0:
        raise ValueError("missing/invalid sequence")
    return value


class BookCache:
    def __init__(self, assets):
        # asset -> {condition_id,event_id,...}, frozen before subscribing.
        self.assets=assets
        self.books={k:Book(v["condition_id"]) for k,v in assets.items()}
        self.stats=Counter()

    def disconnect(self):
        for book in self.books.values(): book.valid=False
        self.stats["disconnects"]+=1

    def _invalidate(self,asset,reason):
        if asset in self.books:
            self.books[asset].valid=False
            self.stats[reason]+=1
        return {asset} if asset in self.books and not self.books[asset].terminal else set()

    def _source(self,raw,at):
        ts=epoch(raw.get("timestamp"))
        if ts is None or ts>at+2: raise ValueError("invalid source timestamp")
        return ts

    def _snapshot(self,msg,received):
        asset=str(msg.get("asset_id")); old=self.books.get(asset)
        if old is None or old.terminal: return set()
        try:
            if str(msg.get("market")).lower()!=old.condition.lower(): raise ValueError("identity")
            publisher=msg.get("epoch")
            if not isinstance(publisher,str) or not publisher: raise ValueError("missing epoch")
            seq=sequence(msg.get("seq")); ts=self._source(msg,received)
            if old.publisher_epoch==publisher and (old.seq>seq or (old.seq==seq and old.source_at>ts)):
                self.stats["old_snapshots_ignored"]+=1
                # If we were invalidated, keep waiting for a sufficiently new snapshot.
                return set() if old.valid else {asset}
            bids,asks=levels(msg,"bids"),levels(msg,"asks")
            if len({p for p,q in bids})!=len(bids) or len({p for p,q in asks})!=len(asks):
                raise ValueError("duplicate price levels")
            segment=old.segment + int(not old.valid or old.publisher_epoch!=publisher)
            self.books[asset]=Book(old.condition,dict(bids),dict(asks),publisher,seq,ts,received,True,False,segment)
            self.stats["snapshots"]+=1
            return set()
        except (ValueError,TypeError,ArithmeticError,KeyError):
            return self._invalidate(asset,"snapshot_invalid")

    def _delta(self,msg,received):
        again=set()
        changes=msg.get("price_changes")
        if not isinstance(changes,list):
            self.stats["malformed_delta"]+=1
            # No asset identity to isolate: fail closed across the connection.
            for asset in self.books: again.update(self._invalidate(asset,"unknown_delta_asset"))
            return again
        # One message may contain both mirrored outcomes. Maintain independent
        # sequences and apply in the supplied arrival order.
        for change in changes:
            if not isinstance(change,dict):
                for asset in self.books: again.update(self._invalidate(asset,"unknown_delta_asset"))
                continue
            asset=str(change.get("asset_id")); b=self.books.get(asset)
            if b is None or b.terminal: continue
            if not b.valid:
                self.stats["deltas_while_invalid"]+=1
                again.add(asset); continue
            try:
                if str(msg.get("market")).lower()!=b.condition.lower(): raise ValueError("identity")
                if change.get("epoch")!=b.publisher_epoch:
                    again.update(self._invalidate(asset,"epoch_change")); continue
                seq=sequence(change.get("seq"))
                if seq<=b.seq:
                    self.stats["duplicate_or_old_delta"]+=1; continue
                if seq!=b.seq+1:
                    again.update(self._invalidate(asset,"sequence_gap")); continue
                ts=self._source(msg,received)
                # Per-asset source time must not move backwards. Receipt time
                # alone cannot make stale exchange data fresh.
                if ts<b.source_at: raise ValueError("source time regressed")
                p,q=decimal(change.get("price")),decimal(change.get("size"))
                side=change.get("side")
                if not 0<p<1 or q<0 or side not in ("BUY","SELL"): raise ValueError("bad level")
                target=b.bids if side=="BUY" else b.asks
                if q==0: target.pop(p,None)
                else: target[p]=q
                # Reported best prices are an independent consistency check.
                for field_name,table,fn,empty in (("best_bid",b.bids,max,Decimal(0)),("best_ask",b.asks,min,Decimal(1))):
                    if change.get(field_name) is not None:
                        expected=fn(table) if table else empty
                        if decimal(change[field_name])!=expected:
                            raise ValueError("best price mismatch")
                b.seq=seq; b.source_at=ts; b.received_at=received
                self.stats["deltas_applied"]+=1
            except (ValueError,TypeError,ArithmeticError,KeyError) as exc:
                self.stats["delta_invalid:"+str(exc)[:80]]+=1
                again.update(self._invalidate(asset,"delta_invalid"))
        return again

    def _resolve(self,msg):
        # Lifecycle indication stops observation; it is not payout evidence.
        condition=str(msg.get("market",msg.get("condition_id",""))).lower()
        ids=msg.get("assets_ids") or msg.get("asset_ids") or []
        if not isinstance(ids,list): ids=[]
        for asset,b in self.books.items():
            if (condition and b.condition.lower()==condition) or asset in map(str,ids):
                b.valid=False; b.terminal=True; self.stats["closed_books"]+=1

    def process(self,raw,received):
        again=set()
        if raw in ("PONG",b"PONG"):
            self.stats["pongs"]+=1; return again
        try: payload=json.loads(raw) if isinstance(raw,(str,bytes)) else raw
        except (ValueError,TypeError):
            self.stats["invalid_json"]+=1
            for asset in self.books: again.update(self._invalidate(asset,"unknown_frame"))
            return again
        for msg in payload if isinstance(payload,list) else [payload]:
            if not isinstance(msg,dict):
                self.stats["invalid_message"]+=1; continue
            kind=msg.get("event_type")
            if kind=="book": again.update(self._snapshot(msg,received))
            elif kind=="price_change": again.update(self._delta(msg,received))
            elif kind=="market_resolved": self._resolve(msg)
            elif kind=="tick_size_change":
                asset=str(msg.get("asset_id"))
                again.update(self._invalidate(asset,"tick_change"))
            else: self.stats["other_messages"]+=1
        return again

    def samples(self,now,max_age=10):
        rows=[]
        for asset,b in self.books.items():
            if not b.valid or b.terminal: continue
            if not (-2<=now-b.source_at<=max_age and 0<=now-b.received_at<=max_age):
                self.stats["stale_samples_skipped"]+=1; continue
            bids=sorted(b.bids.items(),reverse=True); asks=sorted(b.asks.items())
            if not bids or not asks or bids[0][0]>=asks[0][0]:
                self.stats["empty_or_crossed_skipped"]+=1; continue
            features=book_features(bids,asks)
            raw={"bids":[{"price":str(p),"size":str(q)} for p,q in bids],
                 "asks":[{"price":str(p),"size":str(q)} for p,q in asks]}
            rows.append({"asset_id":asset,"condition_id":b.condition,"event_id":self.assets[asset]["event_id"],
                         "sampled_at":now,"received_at":b.received_at,"source_at":b.source_at,
                         "publisher_epoch":b.publisher_epoch,"seq":b.seq,"segment":b.segment,
                         "bid":float(features["bid"]),"ask":float(features["ask"]),
                         "midpoint":float(features["mid"]),"microprice":float(features["microprice"]),
                         "imbalance":float(features["depth_imbalance"]),"raw_book":canonical(raw)})
        return rows


def _has_stream_tables(ledger):
    found={r[0] for r in ledger.db.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('stream_runs','stream_samples')")}
    return {"stream_runs","stream_samples"}.issubset(found)


def init_stream_db(ledger):
    ledger.db.executescript(STREAM_SCHEMA)


def persist_samples(ledger,run_id,rows):
    cols=("event_id","condition_id","asset_id","sampled_at","received_at","source_at",
          "publisher_epoch","seq","segment","bid","ask","midpoint","microprice","imbalance","raw_book")
    with ledger.tx():
        return sum(ledger.db.execute("INSERT OR IGNORE INTO stream_samples(run_id,"+",".join(cols)+") VALUES("+",".join("?" for _ in range(len(cols)+1))+")",
             (run_id,*(r[k] for k in cols))).rowcount for r in rows)


def choose_assets(markets,limit,now,paired=False):
    """Fixed top-volume sample of distinct audited events, optionally including both sides."""
    from research import audit_market
    assets={}; seen=set()
    for market in markets:
        a=audit_market(market,now)
        if not a["pass"] or a["event_id"] in seen: continue
        seen.add(a["event_id"])
        assets[a["asset_ids"][0]]={"condition_id":a["condition_id"],"event_id":a["event_id"],"slug":a["slug"]}
        if paired:
            primary,other=a["asset_ids"]
            assets[primary]["paired_asset"]=other
            assets[other]={"condition_id":a["condition_id"],"event_id":a["event_id"],"slug":a["slug"]}
        if len(assets)>=(2 if paired else 1)*limit: break
    return assets


def capture(ledger,assets,duration=120,sample_seconds=5):
    """Bounded read-only capture. Optional third-party transport, core remains stdlib."""
    if not 5<=duration<=86400 or not 1<=sample_seconds<=60 or not 1<=len(assets)<=100:
        raise ValueError("stream duration 5–86400s, sample interval 1–60s, 1–100 assets")
    try:
        from websockets.sync.client import connect
    except ImportError as exc:
        raise RuntimeError("Optional WebSocket support: pip install -r requirements-stream.txt") from exc
    init_stream_db(ledger)
    start=time.time(); stop=time.monotonic()+duration
    run_id=ledger.db.execute("INSERT INTO stream_runs(started_at,status,requested_assets) VALUES(?,?,?)",
                            (start,"running",len(assets))).lastrowid
    cache=BookCache(assets); count=0; errors=[]; attempts=0
    try:
        while time.monotonic()<stop:
            try:
                timeout=max(1,min(10,stop-time.monotonic()))
                with connect(URL,open_timeout=timeout,close_timeout=1,ping_interval=None,max_size=16*1024*1024) as ws:
                    attempts=0
                    active=[a for a,b in cache.books.items() if not b.terminal]
                    if not active: break
                    ws.send(canonical({"assets_ids":active,"type":"market","custom_feature_enabled":True}))
                    cache.stats["connections"]+=1
                    tick=time.monotonic(); next_ping=tick+10; next_sample=tick+sample_seconds
                    last_receive=tick; last_pong=tick; resync={}; cooldown={}
                    while time.monotonic()<stop:
                        try:
                            raw=ws.recv(timeout=max(.05,min(1,stop-time.monotonic())))
                            at=time.time(); last_receive=time.monotonic()
                            if raw in ("PONG",b"PONG"): last_pong=last_receive
                            wanted=cache.process(raw,at)
                            for asset in wanted: resync.setdefault(asset,cooldown.get(asset,0))
                        except TimeoutError:
                            pass
                        tick=time.monotonic()
                        for asset,due in list(resync.items()):
                            book=cache.books[asset]
                            if book.valid or book.terminal:
                                resync.pop(asset); continue
                            if tick>=due:
                                ws.send(canonical({"assets_ids":[asset],"operation":"unsubscribe"}))
                                ws.send(canonical({"assets_ids":[asset],"operation":"subscribe"}))
                                cache.stats["resubscriptions"]+=1
                                resync[asset]=tick+5
                                cooldown[asset]=tick+5
                        if tick>=next_ping:
                            ws.send("PING"); next_ping=tick+10
                        if tick-last_receive>25 or tick-last_pong>30:
                            raise TimeoutError("stream heartbeat expired")
                        if tick>=next_sample:
                            count+=persist_samples(ledger,run_id,cache.samples(time.time()))
                            next_sample=tick+sample_seconds
                        if all(b.terminal for b in cache.books.values()): break
                    if all(b.terminal for b in cache.books.values()): break
                cache.disconnect()
            except Exception as exc:
                errors.append(f"{type(exc).__name__}: {exc}")
                cache.disconnect(); attempts+=1
                if time.monotonic()<stop: time.sleep(min(10,2**min(attempts,3),max(0,stop-time.monotonic())))
    except KeyboardInterrupt:
        errors.append("interrupted by operator")
    finally:
        summary={"run_id":run_id,"status":"captured" if count else "no_valid_samples",
                 "pairs":{k:v["paired_asset"] for k,v in assets.items() if "paired_asset" in v},
                 "samples":count,"requested_assets":len(assets),"elapsed_seconds":round(time.time()-start,2),
                 "integrity":dict(cache.stats),"connection_errors":errors[-10:],"mode":"SHADOW_ONLY"}
        ledger.db.execute("UPDATE stream_runs SET ended_at=?,status=?,details=? WHERE id=?",
                          (time.time(),summary["status"],canonical(summary),run_id))
    return summary


def evaluate_stream(ledger,run_id=None):
    """Prospective price prediction, not event probability or executable P&L.
    Earliest eligible pair per event for each horizon; no fills or forward fill.
    """
    if not _has_stream_tables(ledger):
        return {"status":"no_stream_runs","reason":"stream tables missing","mode":"SHADOW_ONLY"}
    if run_id is None:
        r=ledger.db.execute("SELECT max(id) FROM stream_runs").fetchone()
        run_id=r[0]
    if run_id is None: return {"status":"no_stream_runs"}
    run=ledger.db.execute("SELECT * FROM stream_runs WHERE id=?",(run_id,)).fetchone()
    if run is None: raise ValueError("unknown stream run")
    samples=[dict(r) for r in ledger.db.execute("SELECT * FROM stream_samples WHERE run_id=? ORDER BY sampled_at,id",(run_id,))]
    by_asset=defaultdict(list)
    for r in samples: by_asset[r["asset_id"]].append(r)
    horizon_results={}
    for name,seconds,tolerance in (("15s",15,5),("1m",60,15),("5m",300,30)):
        pairs=[]
        for rows in by_asset.values():
            times=[x["sampled_at"] for x in rows]
            for a in rows:
                target=a["sampled_at"]+seconds
                # Require actual receipt/source time at or after target.
                i=bisect.bisect_left(times,target)
                for b in rows[i:]:
                    if b["sampled_at"]>target+tolerance: break
                    # No comparison across stream publisher restarts or sequence reset.
                    if b["publisher_epoch"]!=a["publisher_epoch"] or b["segment"]!=a["segment"] or b["seq"]<=a["seq"]: continue
                    if b["received_at"]<target or b["source_at"]<target: continue
                    pairs.append((a,b)); break
        first={}
        for a,b in sorted(pairs,key=lambda pair:(pair[0]["sampled_at"],pair[0]["id"])):
            first.setdefault(a["event_id"],(a,b))
        selected=list(first.values()); n=len(selected)
        base=sum((b["midpoint"]-a["midpoint"])**2 for a,b in selected)
        model=sum((b["midpoint"]-a["microprice"])**2 for a,b in selected)
        # This is only visible-quote roundtrip friction; no fill, depth, or fee claim.
        gross=sum(b["bid"]-a["ask"] for a,b in selected)
        horizon_results[name]={"pairs_descriptive":len(pairs),"distinct_event_pairs":n,
            "midpoint_persistence_mse":base/n if n else None,
            "microprice_mse":model/n if n else None,
            "relative_skill":1-model/base if base>0 else None,
            "gross_ask_to_future_bid_per_share":gross/n if n else None,
            "status":"experimental" if n>=30 else "insufficient_distinct_events"}
    return {"run_id":run_id,"status":run["status"],"samples":len(samples),
            "assets_with_samples":len(by_asset),"horizons":horizon_results,
            "integrity":json.loads(run["details"]) if run["details"] else None,
            "note":"No-stake short-horizon forecast diagnostic, not probability-of-resolution scoring or P&L. Only observed fresh pairs; one first pair per underlying event per horizon. Missing/gapped data remains missing. Correlated event families still limit evidence. Gross quote difference excludes fees, depth and actual execution."}
