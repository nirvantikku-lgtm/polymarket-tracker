# Polymarket Tracker

Live, read-only Python CLI using Polymarket's public Gamma/Data APIs.
No account, no trading, **no auto-trading**. Standard library only, Python 3.10+.

> Signals are simple heuristics, **not financial advice**. No guaranteed profits.
> Prediction markets can lose you all your money; prices already reflect public info.

## Commands

```bash
python3 main.py markets --limit 10          # top markets by 24h volume
python3 main.py leaderboard --period month  # top traders by PnL
python3 main.py search bitcoin
python3 main.py watch --interval 60 --threshold 3   # LIVE: alert on >=3pt Yes moves
python3 main.py whales --min-usd 1000 --limit 10    # recent large trades (size x price)
python3 main.py signals --limit 10          # momentum / spread / volume-liquidity flags
python3 main.py summary --limit 10          # AI summary if a key is set, else raw signals
python3 main.py pick --bankroll 100                 # ONE heuristic candidate (see below)
python3 main.py pick --bankroll 500 --json
python3 main.py arb                                 # negRisk multi-outcome arb scan
python3 main.py liquidity --limit 200               # neglected-market scanner
python3 main.py lanes --top --category sports       # wallet lane stats (paper only)
python3 main.py lanes --wallet 0x... --delay-minutes 5
python3 main.py paper log                           # log today's pick / NO_TRADE
python3 main.py paper evaluate                      # markouts + calibration
python3 main.py markets --csv --out markets.csv     # CSV/JSON export (--json too)
python3 main.py whales --json --out whales.json
```

Watchlist config: copy `config.example.json` to `config.json`, edit keywords /
interval / threshold, then `python3 main.py watch`.

## `pick` — one specific candidate, heuristic only

```bash
python3 main.py pick --bankroll 100   # scans top 50 markets (--limit to change)
```

Filters out extreme prices (<5% or >95%), stale markets (inactive/closed,
not updated in 6h, thin volume/liquidity), then ranks the rest 0-100:
momentum 30 (side follows 1h move) + volume/liquidity 25 + spread 20 +
liquidity depth 15 + recent whale flow aligned with the side 10.
Output: side, entry price, reasons per component, take-profit (+10pts) /
stop (-7pts) / 1h re-evaluation rules, and a stake suggestion of
`2% x score/100` of `--bankroll` — **hard-capped at 2%** ($2 on $100).

> **Not financial advice. You may lose your entire stake.** This is a
> transparent scoring experiment, not an edge; momentum-chasing often loses.
> "No eligible candidate" is a valid result. Check legality/age rules, live
> ask, fees and slippage yourself. The tool never trades.

## v0.3 — measurement first, gates, no-signal allowed

Design rule (from external redesign reviews): **log and measure before
believing any signal.** Complexity without calibration is decoration.

- **`pick` v2 EV gates**: conservative model probability = entry + 50%-shrunk
  momentum/whale edge − half-spread − 1pt costs. All deterministic gates must
  pass (score ≥60, EV ≥3% after costs, spread ≤0.03, liquidity ≥$50k,
  volume ≥$100k, |1h move| ≤15pts — no chasing, entry 10–85¢, resolution
  rules fields present) or the output is **NO TRADE** with the failed gates
  listed and stake $0. No signal is a valid signal.
- **`paper log/list/evaluate`**: appends every pick *and* NO_TRADE to
  `paper_log.jsonl`; evaluate computes markouts (CLV proxy vs current price),
  resolved win/loss, and calibration buckets (model prob vs realized).
  Log ≥100 paper picks before trusting any of it. Paper only, never trades.
- **`arb`**: negRisk multi-outcome groups; buy-all-Yes if ΣbestAsk < 1,
  sell-all if ΣbestBid > 1, edge shown after a fee buffer. Legs without a
  real bid/ask are excluded (mid-price fallback would fake arbs). Augmented
  negRisk (outcome set may grow) is flagged. Gross edge ≠ executable profit.
- **`liquidity`**: neglected-market scanner — liquid but quiet (low
  volume/liquidity), wide spread, stale updates. Deterministic prefilter
  for coverage of markets nobody watches; neglected ≠ mispriced.
- **`lanes`**: wallet/category lane analyzer. Category stats from trade
  history (keyword classification), copy-eligible filter (BUY ≥$5,000,
  price ≤85¢, one bet per game), and a copy-delay simulator (assumed
  adverse drift per minute — stress-test assumption, not measured fills).
  **Paper only.** Trade history alone does not prove a lane is profitable;
  picking the best wallet/category after the fact is selection bias.

### Roadmap (not built yet, in order)

1. Scheduled paper logging (daily `paper log`) → 100+ samples → calibration
   report; kill or reweight signal components that don't calibrate.
2. True CLV: snapshot price at fixed horizons (1h/close) instead of
   evaluate-time markout; order-book depth snapshots for microstructure
   (imbalance, depth-at-best) instead of best bid/ask only.
3. Wallet lane PnL from resolved positions (needs positions API / on-chain
   settlement), walk-forward lane selection to avoid selection bias.
4. Backtester with realistic fills (spread + slippage + delay), no
   lookahead; report drawdown, not just ROI.
5. Alerts bot / dashboard only after 1–4 show something real.

## Optional AI summary (bring your own key)

Set ONE env var; the tool works fine without any. Never commit keys.

```bash
export OPENAI_API_KEY=...      # or ANTHROPIC_API_KEY=... or GEMINI_API_KEY=...
python3 main.py summary
```

It summarizes what moved and risks. It does not recommend trades.

## How could this make money? (honest paths)

1. **Alerts service** - Telegram/Discord bot posting whale trades + price moves;
   charge a small subscription if people actually want it. Needs uptime + users.
2. **Dashboard / content** - daily "biggest movers" posts/videos; monetize via
   audience, sponsors, affiliates where legal. Slow, competitive.
3. **API / data product** - cleaned snapshots, historical CSVs, signal feed for
   other builders. Needs reliability and differentiation.
4. **Freelance proof** - portfolio piece for analytics internships/jobs; often
   the most realistic near-term return for a student.
5. **Trading yourself** - highest risk, most people lose; spreads, fees, slippage,
   and better-informed traders are against you. This tool gives no edge guarantee.
   Check age/location legality before any real-money prediction market use.

Risks: API/rate-limit changes, stale prices, whale trades can be hedges or noise,
leaderboard PnL is survivorship-biased, AI summaries can hallucinate.

## APIs

Gamma `gamma-api.polymarket.com/markets`, `/events`, `/public-search`;
Data `data-api.polymarket.com/v2/leaderboard`, `/v2/trades`. Respect rate limits;
poll no faster than ~30-60s.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

MIT License.
