"""Persistent, paper-only research ledger. SQLite transactions protect cash."""
from core.config import settings
from core.database import migrate
from execution.checks import check
from execution.settlements import MALFORMED_ERRORS, resolve_batch
import csv
import json
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal as D, ROUND_DOWN
from pathlib import Path
from urllib.parse import quote
from lab_profiles import FLOORS
from research import (MODEL_VERSION, HORIZONS, audit_market, canonical, decimal,
    epoch, fee_assumption, fingerprint, grid_price, iso, liquidation,
    simulate_buy, validate_book, book_features)

DEFAULT_DB = "paper.sqlite3"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS account (id INTEGER PRIMARY KEY CHECK(id=1), initial_cash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS signals (
 id TEXT PRIMARY KEY, observed_at REAL NOT NULL, decision TEXT NOT NULL,
 status TEXT NOT NULL, reason TEXT, condition_id TEXT, asset_id TEXT,
 event_id TEXT, outcome TEXT, probability REAL, baseline REAL, cutoff REAL,
 model_version TEXT NOT NULL, payload TEXT NOT NULL, legacy INTEGER NOT NULL DEFAULT 0,
 fill TEXT, fill_at REAL, fee_rate TEXT, payout TEXT, settled_at REAL, settlement TEXT
);
CREATE INDEX IF NOT EXISTS signal_status ON signals(status);
CREATE TABLE IF NOT EXISTS observations (
 id INTEGER PRIMARY KEY, signal_id TEXT NOT NULL REFERENCES signals(id),
 horizon TEXT NOT NULL, observed_at REAL NOT NULL, mid TEXT NOT NULL, bid TEXT NOT NULL,
 exit_value TEXT, raw_book TEXT NOT NULL, UNIQUE(signal_id,horizon)
);
CREATE TABLE IF NOT EXISTS books (
 id INTEGER PRIMARY KEY, asset_id TEXT NOT NULL, condition_id TEXT NOT NULL,
 received_at REAL NOT NULL, raw_book TEXT NOT NULL,
 UNIQUE(asset_id,received_at)
);
CREATE INDEX IF NOT EXISTS book_asset_time ON books(asset_id,received_at);
CREATE TABLE IF NOT EXISTS scan_runs (
 id INTEGER PRIMARY KEY, started_at REAL NOT NULL, completed_at REAL NOT NULL,
 strategy TEXT NOT NULL, status TEXT NOT NULL, summary TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS scan_run_time ON scan_runs(started_at);
CREATE TABLE IF NOT EXISTS shadow_forecasts (
 strategy TEXT NOT NULL, event_id TEXT NOT NULL, condition_id TEXT NOT NULL,
 asset_id TEXT NOT NULL, outcome TEXT NOT NULL, observed_at REAL NOT NULL,
 probability REAL NOT NULL, baseline REAL NOT NULL, payload TEXT NOT NULL,
 checked_at REAL, verified_at REAL, payout TEXT, settlement TEXT,
 PRIMARY KEY(strategy,event_id)
);
CREATE INDEX IF NOT EXISTS forecast_pending ON shadow_forecasts(payout,checked_at);
"""


class Ledger:
    def __init__(self, path, read_only=False):
        self.read_only = bool(read_only)
        self._settle_retries = {}
        if self.read_only:
            resolved = Path(path).expanduser().resolve()
            if not resolved.is_file():
                raise FileNotFoundError(f"database not found: {resolved}")
            self.limits = self.switch = None
            uri = "file:" + quote(str(resolved), safe="/") + "?mode=ro"
            self.db = sqlite3.connect(uri, uri=True, timeout=10, isolation_level=None)
            self.db.row_factory = sqlite3.Row
            self.db.execute("PRAGMA query_only=ON")
            self.db.execute("PRAGMA busy_timeout=10000")
            return
        self.limits,self.switch,_,_=settings()
        self.db=sqlite3.connect(path, timeout=10, isolation_level=None)
        self.db.row_factory=sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA busy_timeout=10000")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(_SCHEMA)
        migrate(self.db)

    def __enter__(self): return self
    def __exit__(self,*args): self.db.close()

    @contextmanager
    def tx(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.db.rollback()
            raise
        else:
            self.db.commit()

    def initial(self):
        r=self.db.execute("SELECT initial_cash FROM account WHERE id=1").fetchone()
        return decimal(r[0]) if r else None

    def init_account(self, bankroll):
        amount=decimal(bankroll)
        if amount<=0: raise ValueError("paper bankroll must be positive")
        with self.tx():
            old=self.initial()
            if old is None:
                self.db.execute("INSERT INTO account VALUES (1,?)",(str(amount),))
            elif old != amount:
                raise ValueError(f"paper ledger initialized at {old}; use that bankroll or a separate --db")

    def rows(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM signals ORDER BY observed_at,id")]

    def get(self, signal_id):
        row=self.db.execute("SELECT * FROM signals WHERE id=?",(signal_id,)).fetchone()
        return dict(row) if row else None

    def cash(self):
        cash=self.initial()
        if cash is None: return None
        for row in self.db.execute("SELECT fill,payout FROM signals WHERE fill IS NOT NULL"):
            f=json.loads(row["fill"])
            cash -= decimal(f["total_cost"])
            if row["payout"] is not None:
                cash += decimal(f["shares"])*decimal(row["payout"])
        return cash

    def record(self, pick, now, market=None, legacy=False, legacy_id=None, scan=None, strategy=MODEL_VERSION, slot_seconds=300):
        p=pick or {}
        decision=p.get("ev",{}).get("decision","NO_TRADE")
        status="legacy_observation" if legacy else ("pending" if decision=="TRADE_CANDIDATE" else "no_trade")
        audit=audit_market(market,now) if market else None
        asset, condition, event, outcome, cutoff = (None,)*5
        reason=None
        if audit:
            condition=audit["condition_id"]
            idx=p.get("side_index")
            if isinstance(idx,int) and 0<=idx<len(audit["asset_ids"]):
                asset=audit["asset_ids"][idx]
                outcome=audit["outcomes"][idx]
            event=audit["event_id"]
            cutoff=epoch(market.get("gameStartTime"))
            if cutoff is not None and cutoff<=now:
                cutoff=None
        if status=="pending":
            if not audit or not audit["pass"] or not asset or not event or outcome!=p.get("side"):
                status="rejected"
                reason="market identity/rules/coverage audit failed"
        if decision!="TRADE_CANDIDATE":
            reason=", ".join(p.get("ev",{}).get("failed_gates",[])) or "no eligible candidate"
        # Stable five-minute decision slot; same market/side cannot inflate sample counts.
        key={"slot":int(now//slot_seconds),"condition":condition or p.get("slug"),
             "asset":asset or p.get("side"),"model":strategy}
        if slot_seconds!=300: key["slot_seconds"]=slot_seconds
        sid=legacy_id or fingerprint(key)
        payload={"pick":pick,"audit":audit,"scan":scan,"mode":"PAPER_ONLY"}
        with self.tx():
            cur=self.db.execute("""INSERT OR IGNORE INTO signals
            (id,observed_at,decision,status,reason,condition_id,asset_id,event_id,outcome,probability,baseline,cutoff,model_version,payload,legacy)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (sid,now,decision,status,reason,condition,asset,event,outcome,
                 p.get("ev",{}).get("model_prob_conservative"),p.get("entry_price"),
                 cutoff,"v0.3-legacy" if legacy else strategy,canonical(payload),int(legacy)))
        return self.get(sid),cur.rowcount==1

    def record_scan(self,started,completed,strategy,status,summary,payload):
        """Raw scan observations are not independent bets or settled examples."""
        with self.tx():
            cur=self.db.execute("INSERT INTO scan_runs(started_at,completed_at,strategy,status,summary,payload) VALUES(?,?,?,?,?,?)",
                (started,completed,strategy,status,canonical(summary),canonical(payload)))
        return cur.lastrowid

    def forecast_events(self,strategy):
        return {r[0] for r in self.db.execute("SELECT event_id FROM shadow_forecasts WHERE strategy=?",(strategy,))}

    def add_forecasts(self,strategy,now,items):
        """First frozen audited forecast per event, independent of fill selection."""
        added=0
        with self.tx():
            for pick,audit in items:
                idx=pick["side_index"]
                asset=audit["asset_ids"][idx]; outcome=audit["outcomes"][idx]
                p=decimal(pick["ev"]["model_prob_conservative"]); baseline=decimal(pick["entry_price"])
                if not (0<p<1 and 0<baseline<1) or outcome!=pick["side"]: continue
                added+=self.db.execute("""INSERT OR IGNORE INTO shadow_forecasts
                    (strategy,event_id,condition_id,asset_id,outcome,observed_at,probability,baseline,payload)
                    VALUES(?,?,?,?,?,?,?,?,?)""",
                    (strategy,audit["event_id"],audit["condition_id"],asset,outcome,now,float(p),float(baseline),
                     canonical({"pick":pick,"rules_hash":audit["rules_hash"],"mode":"FORECAST_ONLY"}))).rowcount
        return added

    def settle_forecasts(self,api,now=None):
        """Bound one batch to 50 unique outcomes per cycle; rotate pending checks."""
        now=time.time() if now is None else now
        rows=[dict(r) for r in self.db.execute("""SELECT s.*,COALESCE(f.failures,0) failures
          FROM shadow_forecasts s LEFT JOIN forecast_retries f USING(strategy,event_id)
          WHERE payout IS NULL AND (checked_at IS NULL OR checked_at<?)
          AND (retry_at IS NULL OR retry_at<=?)
          ORDER BY COALESCE(checked_at,0),observed_at LIMIT 50""",(now-60,now))]
        if not rows:
            return {"checked":0,"resolved":0,"error":None,"deferred":0,"malformed":0,"transient":0,"unvisited":0}
        good,malformed,transient,unvisited,errors=resolve_batch(api,rows)
        resolved=0
        with self.tx():
            # Unvisited rows (call budget exhausted) are left untouched so healthy
            # tokens are never penalized or delayed behind unrelated failures.
            for row in malformed:
                key=(row["strategy"],row["event_id"])
                self.db.execute("UPDATE shadow_forecasts SET checked_at=? WHERE strategy=? AND event_id=?",(now,*key))
                self.db.execute("INSERT OR REPLACE INTO forecast_retries VALUES(?,?,?,?)",
                    (*key,row["failures"]+1,now+min(3600,60*2**min(6,row["failures"]))))
            for row in transient:
                key=(row["strategy"],row["event_id"])
                self.db.execute("UPDATE shadow_forecasts SET checked_at=? WHERE strategy=? AND event_id=?",(now,*key))
                # Transient transport/5xx failures wait 60s without inflating permanent
                # malformed-row exponential backoff.
                self.db.execute("INSERT OR REPLACE INTO forecast_retries VALUES(?,?,?,?)",
                    (*key,row["failures"],now+60))
            for row,p in good:
                self.db.execute("DELETE FROM forecast_retries WHERE strategy=? AND event_id=?",(row["strategy"],row["event_id"]))
                self.db.execute("UPDATE shadow_forecasts SET checked_at=? WHERE strategy=? AND event_id=?",(now,row["strategy"],row["event_id"]))
                if p is not None:
                    y=decimal(p["payout"])
                    if not 0<=y<=1: continue
                    resolved+=self.db.execute("""UPDATE shadow_forecasts SET verified_at=?,payout=?,settlement=?
                       WHERE strategy=? AND event_id=? AND payout IS NULL""",
                       (now,str(y),canonical(p),row["strategy"],row["event_id"])).rowcount
        return {"checked":len(good),"resolved":resolved,"error":errors[0] if errors else None,
                "deferred":len(malformed)+len(transient),"malformed":len(malformed),
                "transient":len(transient),"unvisited":len(unvisited)}

    def forecast_report(self):
        from validation import prospective_report
        cohorts={}
        locked={}
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='forecast_studies'").fetchone():
            locked={r["strategy"]:(r["created_at"],r["enroll_until"]) for r in self.db.execute(
                "SELECT * FROM forecast_studies WHERE final_report IS NULL")}
        withheld=0
        for r in self.db.execute("SELECT * FROM shadow_forecasts ORDER BY observed_at,event_id"):
            interval=locked.get(r["strategy"])
            if interval and interval[0]<=r["observed_at"]<interval[1]:
                withheld+=1
                continue
            cohorts.setdefault(r["strategy"],[]).append(dict(r))
        return {"forecasts":sum(len(v) for v in cohorts.values())+withheld,"locked_forecasts":withheld,"cohorts":{k:prospective_report(v) for k,v in cohorts.items()},
                "note":"Forecasts are not paper fills and never count toward the 100-settled-fill milestone."}

    def previously_filled_events(self):
        return {r[0] for r in self.db.execute("SELECT DISTINCT event_id FROM signals WHERE fill IS NOT NULL") if r[0]}

    def open_cost(self):
        return sum((decimal(json.loads(r[0])["total_cost"]) for r in self.db.execute(
            "SELECT fill FROM signals WHERE status='filled' AND fill IS NOT NULL")),D(0))

    def import_legacy(self,path):
        """Idempotent import; never invent historical fills or settlements."""
        file=Path(path)
        if not file.exists(): return {"imported":0,"invalid":0}
        imported=invalid=0
        for line in file.read_text().splitlines():
            if not line.strip(): continue
            try:
                rec=json.loads(line)
                if not isinstance(rec,dict): raise ValueError()
                if rec.get("signal_id") and self.get(rec["signal_id"]): continue
                at=epoch(rec.get("logged_at"))
                if at is None: raise ValueError()
                _,new=self.record(rec.get("pick"),at,legacy=True,
                                  legacy_id="legacy-"+fingerprint(rec))
                imported+=int(new)
            except (ValueError,TypeError,AttributeError):
                invalid+=1
        return {"imported":imported,"invalid":invalid}

    def reject(self,sid,reason):
        with self.tx():
            self.db.execute("UPDATE signals SET status='rejected',reason=? WHERE id=? AND status='pending'",(reason,sid))
        return self.get(sid)

    def remember_book(self,row,book,at):
        self.db.execute("INSERT OR IGNORE INTO books(asset_id,condition_id,received_at,raw_book) VALUES(?,?,?,?)",
                        (row["asset_id"],row["condition_id"],at,canonical(book)))

    def fill(self,sid,market,book,received_at,latency,override_bps=None):
        """A fresh recorded quote after the requested latency is mandatory.
        One simulated fill per underlying event, strict cash, 2% per-fill / 10% open cap."""
        with self.tx():
            row=self.get(sid)
            if not row or row["status"]!="pending": return row
            pick=json.loads(row["payload"])["pick"]
            audit=audit_market(market,received_at)
            original=json.loads(row["payload"])["audit"]
            try:
                if not audit["pass"] or audit["rules_hash"]!=original["rules_hash"] or audit["condition_id"]!=row["condition_id"] or audit["event_id"]!=row["event_id"] or audit["asset_ids"]!=original["asset_ids"] or audit["outcomes"]!=original["outcomes"]:
                    raise ValueError("market identity/rules changed or audit failed")
                refreshed=float(market.get("secondsDelay") or 0)
                if not 0<=refreshed<=60 or not 0<=latency<=60:
                    raise ValueError("unsupported market delay")
                latency=max(latency,refreshed)
                if received_at < row["observed_at"]+latency:
                    raise ValueError("quote taken before modeled latency")
                if received_at-row["observed_at"] > latency+60:
                    raise ValueError("signal expired before quote received")
                bids,asks=validate_book(book,row["asset_id"],row["condition_id"],received_at)
                if asks[0][0]-bids[0][0]>D("0.03"):
                    raise ValueError("actual order-book spread exceeds 3 points")
                if epoch(book["timestamp"]) < row["observed_at"]+latency:
                    raise ValueError("source quote predates modeled latency")
                self.remember_book(row,book,received_at)
                if self.db.execute("SELECT 1 FROM signals WHERE event_id=? AND fill IS NOT NULL LIMIT 1",(row["event_id"],)).fetchone():
                    raise ValueError("already exposed to this underlying event")
                initial,cash=self.initial(),self.cash()
                if initial is None or cash is None: raise ValueError("paper account not initialized")
                budget=min(decimal(pick["stake"]),initial*D("0.02"),cash,initial*D("0.10")-self.open_cost())
                # Existing 2% cap, with no leverage/no deposit.
                if budget<=0: raise ValueError("no available paper capital or 10% aggregate open cap reached")
                rate,fee_source=fee_assumption(market,override_bps)
                tick=decimal(book.get("tick_size"))
                limit=grid_price(min(decimal(pick["entry_price"])+D("0.02"),D("0.97")),tick,ROUND_DOWN)
                min_order=market.get("orderMinSize")
                if min_order is None:
                    # Do not infer shares vs notional from undocumented fields.
                    raise ValueError("minimum notional not confirmed")
                min_shares=book.get("min_order_size")
                if min_shares is None: raise ValueError("minimum share quantity not confirmed")
                if decimal(min_order)<=0 or decimal(min_shares)<=0: raise ValueError("invalid minimum order constraints")
                f=simulate_buy(book,budget,rate,limit,min_order,min_shares)
                # Verify the re-priced hypothesis clears the same 3% threshold.
                # v0.3 heuristic probability already includes an old cost haircut;
                # this additional fee-inclusive check is intentionally conservative.
                effective=decimal(f["total_cost"])/decimal(f["shares"])
                floor=FLOORS.get(row["model_version"],D(".03"))
                net_ev=decimal(row["probability"])/effective-1
                if floor is not None and net_ev<floor:
                    raise ValueError("re-priced paper EV below gate")
                f.update({"estimated_net_ev":str(net_ev),"ev_floor":str(floor) if floor is not None else None,
                          "no_edge_control":row["model_version"] in FLOORS and floor is None})
                f.update({"fee_source":fee_source,"fee_rate":rate["rate"],"fee_model":rate,"limit_price":str(limit),
                          "book_features":book_features(bids,asks),
                          "slippage_vs_signal_points":str((decimal(f["average_price"])-decimal(pick["entry_price"]))*100),
                          "requested_budget":str(budget),"latency_seconds":received_at-row["observed_at"],
                          "source_quote_timestamp":book.get("timestamp"),
                          "take_profit_heuristic":str(grid_price(min(decimal(f["average_price"])+D(".10"),D(".95")),tick)),
                          "stop_heuristic":str(grid_price(max(decimal(f["average_price"])-D(".07"),D(".02")),tick))})
                check(self.db,initial,row,market,book,f["total_cost"],received_at,self.limits,self.switch)
                self.db.execute("UPDATE signals SET status='filled',fill=?,fill_at=?,fee_rate=? WHERE id=?",
                                (canonical(f),received_at,rate["rate"],sid))
            except (ValueError,TypeError,KeyError,ArithmeticError) as exc:
                self.db.execute("UPDATE signals SET status='rejected',reason=? WHERE id=?",(str(exc),sid))
        return self.get(sid)

    def expire_pending(self, now=None):
        now=time.time() if now is None else now
        with self.tx():
            return self.db.execute("UPDATE signals SET status='rejected',reason='interrupted or expired pending simulation' WHERE status='pending' AND observed_at<?",(now-180,)).rowcount

    def settle(self,api,now=None):
        now=time.time() if now is None else now
        result={"settled":0,"unresolved":0,"deferred":0,"errors":[]}
        for row in self.rows():
            if row["status"]!="filled": continue
            retry=self._settle_retries.get(row["id"])
            if retry and retry[1]>now:
                result["deferred"]+=1
                continue
            try:
                resolved=api.final_payout(row["asset_id"],row["condition_id"],row["outcome"])
                self._settle_retries.pop(row["id"],None)
                if resolved is None:
                    result["unresolved"]+=1
                    continue
                payout=decimal(resolved["payout"])
                if not 0<=payout<=1: raise ValueError("invalid payout")
                with self.tx():
                    cur=self.db.execute("UPDATE signals SET status='settled',payout=?,settled_at=?,settlement=? WHERE id=? AND status='filled'",
                        (str(payout),now,canonical(resolved),row["id"]))
                result["settled"]+=cur.rowcount
            except Exception as exc:
                failures=retry[0] if retry else 0
                if isinstance(exc,MALFORMED_ERRORS):
                    failures+=1
                    backoff=min(3600,60*2**min(6,failures-1))
                    kind="malformed"
                else:
                    backoff=60
                    kind="transient"
                self._settle_retries[row["id"]]=(failures,now+backoff)
                result["errors"].append({"id":row["id"],"kind":kind,"reason":str(exc)})
        return result

    def sample(self,api,clock=time.time):
        result={"observations":0,"missed_windows":0,"errors":[]}
        for row in self.rows():
            if row["status"]!="filled": continue
            now=clock()
            elapsed=now-row["fill_at"]
            existing={r[0] for r in self.db.execute("SELECT horizon FROM observations WHERE signal_id=?",(row["id"],))}
            due=[k for k,(sec,tol) in HORIZONS.items() if k not in existing and sec<=elapsed<=sec+tol]
            result["missed_windows"]+=sum(k not in existing and elapsed>sec+tol for k,(sec,tol) in HORIZONS.items())
            if row["cutoff"] and "pre_event" not in existing and 0<row["cutoff"]-now<=300:
                due.append("pre_event")
            # Store every valid observed book for wallet replay, even outside markout windows.
            try:
                book=api.book(row["asset_id"])
                received=clock()
                bids,asks=validate_book(book,row["asset_id"],row["condition_id"],received)
                f=json.loads(row["fill"])
                mid=(bids[0][0]+asks[0][0])/2
                exit_val=liquidation(book,f["shares"],f.get("fee_model",row["fee_rate"]))
                with self.tx():
                    self.remember_book(row,book,received)
                    for k in due:
                        if k=="pre_event":
                            if not 0<row["cutoff"]-received<=300 or not 0<row["cutoff"]-epoch(book["timestamp"])<=300: continue
                        else:
                            sec,tol=HORIZONS[k]
                            if not sec<=received-row["fill_at"]<=sec+tol or not sec<=epoch(book["timestamp"])-row["fill_at"]<=sec+tol: continue
                        cur=self.db.execute("""INSERT OR IGNORE INTO observations
                          (signal_id,horizon,observed_at,mid,bid,exit_value,raw_book) VALUES(?,?,?,?,?,?,?)""",
                            (row["id"],k,received,str(mid),str(bids[0][0]),str(exit_val) if exit_val is not None else None,canonical(book)))
                        result["observations"]+=cur.rowcount
            except Exception as exc:
                result["errors"].append({"id":row["id"],"reason":str(exc)})
        return result

    def report(self):
        rows=self.rows()
        initial=self.initial()
        settled=[r for r in rows if r["status"]=="settled"]
        filled=[r for r in rows if r["fill"] is not None]
        total_cost=sum((decimal(json.loads(r["fill"])["total_cost"]) for r in settled),D(0))
        pnl=D(0)
        high=equity=initial or D(0)
        dd=D(0)
        win=loss=flat=0
        calibration={}
        brier=[]
        out=[]
        # Inconsistent chronology at equal settlement timestamps is grouped.
        changes={}
        for row in settled:
            f=json.loads(row["fill"])
            payout=decimal(row["payout"])
            profit=decimal(f["shares"])*payout-decimal(f["total_cost"])
            pnl+=profit
            win+=profit>0; loss+=profit<0; flat+=profit==0
            changes[row["settled_at"]]=changes.get(row["settled_at"],D(0))+profit
            if payout in (0,1) and row["probability"] is not None and row["baseline"] is not None:
                p,ref=float(row["probability"]),float(row["baseline"])
                if 0<=p<=1 and 0<=ref<=1:
                    brier.append(((p-float(payout))**2,(ref-float(payout))**2))
                    bucket=min(9,int(p*10))
                    calibration.setdefault(bucket,[]).append((p,float(payout)))
        for when,delta in sorted(changes.items()):
            equity+=delta; high=max(high,equity); dd=max(dd,high-equity)
        for row in rows:
            f=json.loads(row["fill"]) if row["fill"] else None
            observations=[]
            profit=None
            if f:
                if row["payout"] is not None:
                    profit=str(decimal(f["shares"])*decimal(row["payout"])-decimal(f["total_cost"]))
                for obs in self.db.execute("SELECT * FROM observations WHERE signal_id=? ORDER BY observed_at",(row["id"],)):
                    observations.append({"horizon":obs["horizon"],"observed_at":iso(obs["observed_at"]),
                      "mid_markout_pts":float((decimal(obs["mid"])-decimal(f["average_price"]))*100),
                      "executable_net_markout_usd":str(decimal(obs["exit_value"])-decimal(f["total_cost"])) if obs["exit_value"] is not None else None})
            out.append({"signal_id":row["id"],"logged_at":iso(row["observed_at"]),"decision":row["decision"],
                        "status":row["status"],"reason":row["reason"],"legacy":bool(row["legacy"]),
                        "event_id":row["event_id"],"model_version":row["model_version"],"pick":json.loads(row["payload"])["pick"],
                        "fill":f,"payout":row["payout"],"settled_pnl":profit,"observations":observations})
        bm=sum(x[0] for x in brier)/len(brier) if brier else None
        bb=sum(x[1] for x in brier)/len(brier) if brier else None
        markouts={}
        for item in out:
            for obs in item["observations"]:
                h=obs["horizon"]
                g=markouts.setdefault(h,{"n":0,"mid_sum":0.0,"net_n":0,"net_sum":D(0)})
                g["n"]+=1
                g["mid_sum"]+=obs["mid_markout_pts"]
                if obs["executable_net_markout_usd"] is not None:
                    g["net_n"]+=1
                    g["net_sum"]+=decimal(obs["executable_net_markout_usd"])
        cohorts={}
        for r in rows:
            name=r["model_version"]
            c=cohorts.setdefault(name,{"signals":0,"fills":0,"settled":0,"events":set(),
                "settled_pnl":D(0),"brier":0.0,"baseline_brier":0.0,"binary_n":0})
            c["signals"]+=1
            if r["fill"] is not None: c["fills"]+=1
            if r["status"]!="settled": continue
            c["settled"]+=1; c["events"].add(r["event_id"])
            f=json.loads(r["fill"]); y=decimal(r["payout"])
            c["settled_pnl"]+=decimal(f["shares"])*y-decimal(f["total_cost"])
            if y in (0,1) and r["probability"] is not None and r["baseline"] is not None:
                p,q=float(r["probability"]),float(r["baseline"])
                if 0<=p<=1 and 0<=q<=1:
                    c["binary_n"]+=1; c["brier"]+=(p-float(y))**2; c["baseline_brier"]+=(q-float(y))**2
        cohort_report={}
        for name,c in cohorts.items():
            n=c["binary_n"]
            cohort_report[name]={"signals":c["signals"],"fills":c["fills"],"settled":c["settled"],
                "unique_settled_events":len(c["events"]-{None}),"realized_pnl":str(c["settled_pnl"]),
                "binary_n":n,"brier":c["brier"]/n if n else None,"baseline_brier":c["baseline_brier"]/n if n else None}
        scans=self.db.execute("SELECT count(*),sum(status='ok'),sum(status='error') FROM scan_runs").fetchone()
        return {"scan_runs":scans[0],"successful_scans":scans[1] or 0,"failed_scans":scans[2] or 0,
            "aggregate_open_cost":str(self.open_cost()),"cohorts":cohort_report,"signals":len(rows),"legacy_observations":sum(r["legacy"] for r in rows),
            "no_trade":sum(r["decision"]=="NO_TRADE" for r in rows if not r["legacy"]),
            "rejected":sum(r["status"]=="rejected" for r in rows),
            "pending":sum(r["status"]=="pending" for r in rows),"simulated_fills":len(filled),
            "settled":len(settled),"open":len(filled)-len(settled),
            "unique_settled_events":len({r["event_id"] for r in settled if r["event_id"]}),
            "initial_cash":str(initial) if initial is not None else None,
            "available_cash":str(self.cash()) if initial is not None else None,
            "realized_net_pnl":str(pnl),"return_on_settled_cost":float(pnl/total_cost) if total_cost else None,
            "wins":win,"losses":loss,"flat":flat,"win_rate":win/len(settled) if settled else None,
            "realized_only_dollar_drawdown":str(dd),
            "realized_return_on_initial_cash":float(pnl/initial) if initial else None,
            "markout_summary":{h:{"n":g["n"],"average_mid_points":g["mid_sum"]/g["n"],
                "executable_n":g["net_n"],"average_executable_net_usd":str(g["net_sum"]/g["net_n"]) if g["net_n"] else None}
                for h,g in markouts.items()},
            "brier_score":bm,"market_proxy_brier":bb,"brier_skill":1-bm/bb if bb and bm is not None else None,
            "binary_evaluation_n":len(brier),"calibration":[{"bucket":f"{k*10}-{(k+1)*10}%","n":len(v),
                "avg_model_prob":sum(x[0] for x in v)/len(v),"realized_win_rate":sum(x[1] for x in v)/len(v)}
                for k,v in sorted(calibration.items())],
            "rows":out,
            "note":"Paper only. Drawdown is realized-only, not marked equity. Brier compares an uncalibrated heuristic with its logged Gamma price proxy on settled fills only; selection-biased, not proof of skill. Pre-event markouts use scheduled start, not guaranteed true close. Missing windows are not backfilled."}

    def validate(self):
        report=self.report()
        n=report["unique_settled_events"]
        return {"status":"EXPERIMENTAL","unique_settled_events":n,"initial_sample_milestone":100,
                "sample_milestone_met":n>=100,"brier_skill":report["brier_skill"],
                "note":"No promotion or live-trading authorization. Requires independent walk-forward and prospective evaluation, uncertainty, data coverage and execution stress tests."}

    def delayed_wallet_markouts(self,crossings,delay_minutes):
        """Look up observed quotes, never infer historical fills.
        Trade timestamp is not first observable time; these are optimistic
        retrospective price comparisons, not a copy-trading backtest."""
        delay=float(delay_minutes)*60
        if not 0<=delay<=86400: raise ValueError("invalid replay delay")
        results=[]
        for c in crossings:
            trigger=epoch(c.get("timestamp"))
            if trigger is None: continue
            target=trigger+delay
            row=self.db.execute("""SELECT * FROM books WHERE asset_id=? AND condition_id=?
                AND received_at>=? AND received_at<=? ORDER BY received_at LIMIT 1""",
                (c["asset_id"],c["condition_id"],target,target+60)).fetchone()
            entry=dict(c,target_time=iso(target),status="missing_recorded_quote")
            if row:
                try:
                    raw=json.loads(row["raw_book"])
                    _,asks=validate_book(raw,c["asset_id"],c["condition_id"],row["received_at"])
                    if epoch(raw["timestamp"])<target:
                        raise ValueError("quote source time precedes replay target")
                    entry.update(status="observed_ask",quote_time=iso(row["received_at"]),
                        best_ask=str(asks[0][0]),adverse_price_points=float((asks[0][0]-decimal(c["trigger_price"]))*100))
                except (ValueError,TypeError,KeyError):
                    entry["status"]="invalid_recorded_quote"
            results.append(entry)
        return {"rows":results,"observed":sum(r["status"]=="observed_ask" for r in results),
                "note":"Retrospective order-book ask comparison only, not fills, P&L or measured news latency; first public observation time may be later than trade time. Missing data stays missing."}

    def export_csv(self,path):
        fields=["signal_id","logged_at","decision","status","reason","legacy","event_id","model_version","pick","fill","payout","settled_pnl","observations"]
        with open(path,"w",newline="") as f:
            writer=csv.DictWriter(f,fieldnames=fields)
            writer.writeheader()
            for row in self.report()["rows"]:
                writer.writerow({k:canonical(v) if isinstance(v,(dict,list)) else v for k,v in row.items()})
