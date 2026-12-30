# Polymarket Tracker

Live, read-only Python CLI using Polymarket's public Gamma/Data APIs.
No account, no trading, **no auto-trading**. Standard library only, Python 3.10+.

> Signals are simple heuristics, **not financial advice**. No guaranteed profits.
> Prediction markets can lose you all your money; prices already reflect public info.

## Research platform v0.17

This branch includes the v0.16 sports work and preserves the existing command entry points. It uses separate paper accounts, never submits orders and does not require a wallet. The core CLI uses Python 3.10+ and the standard library. Stream capture also needs the optional WebSocket dependency.

### Inspect a research directory

Use the directory containing `paper.sqlite3` and the optional `lab/lab-{moderate,experimental,control}.sqlite3` databases. Missing sources are shown explicitly. These commands never initialize accounts.

```sh
python3 dashboard.py --root .                   # http://127.0.0.1:8765
python3 dashboard.py --root . --performance     # filtered metrics API defaults as JSON
python3 -m analytics.monitor --root . --out reports --interval 900
```

The monitor writes an atomic latest snapshot and one file per UTC day, replacing that day's earlier snapshot. It emits changed alerts to stderr. Omit the interval for a single run. Docker users can run `docker compose --profile reports up -d --build reports` against the shared volume. No external messages are sent.

The dashboard reads candidate decisions only. It excludes legacy imports, no-trade scans and locked shadow studies. Filter by model, estimated category, days since decision, minimum liquidity and baseline price. A positive liquidity threshold excludes unknown liquidity. Historical category labels use keywords. The unfiltered status API remains at `/api/status`. Example query for the performance API is `/api/performance?days=30&low=0.2&high=0.8&liquidity=10000&category=sports`.

- Fill rate includes rejected and pending candidates in its denominator. Open cost, fees on all fills and realized net returns are shown separately. Drawdown groups simultaneous settlements. The closing proxy uses a recorded pre-event midpoint minus entry, in percentage points. Missing observations stay missing.
- ROI intervals resample settled events as clusters. Calibration and Brier scores use the first filled forecast per event with a binary settlement. At least 30 non-tied events are required for the two-sided paired sign test on squared errors. Holm correction covers testable models in the current view. It cannot correct repeated exploration of filters.
- Walk-forward folds begin after 50 events and test the next 30. The training set includes only results known before the fold. The fit chooses a weight from 0, .25, .5, .75 and 1 on the model relative to baseline by training Brier score. Incomplete folds are omitted. Treat results as exploratory, particularly for correlated markets.

### Compare nine rules on recorded quotes

```sh
python3 -m pip install -r requirements-stream.txt
python3 main.py paper stream --paired --stream-assets 12 --stream-seconds 300 --sample-seconds 5
python3 -m analytics.compare --db paper.sqlite3 --fee-bps 100 --latency 5 --horizon 15
```

Use `--run ID` for an older completed capture. The optional paired mode records both outcomes of up to 50 audited binary events. Existing single-side runs remain usable. The first fresh quote 15–20 seconds after the initial sample anchors each event. The replay uses five shares per leg, a one-point entry cap above the observed ask, a flat fee stress on both sides and full displayed depth. It requires later quotes with continuous sequence history. These are short-horizon markouts, not verified fills or settlement returns. Paired arbitrage requires synchronized entries below combined payout after fees and synchronized exits. It does not model legging risk or guaranteed redemption.

The rules are always entering the first outcome, seeded random participation, momentum, reversal, imbalance, whale accumulation, ranked wallet buying, sports consensus and paired arbitrage. Single-leg rules share identical fills on matched entries. Compare selection using incremental P&L per evaluable event versus always entering. Abstentions contribute zero strategy P&L. Missing evidence, failed execution and missing exits do not enter the paired estimate. Check their counts and unpriced cost before interpreting any result.

Optional `--evidence observations.jsonl` accepts one JSON object per line. Supply only contemporaneously recorded signals for the first outcome. A row may contain any subset of the three signal values.

```json
{"asset_id":"A","condition_id":"C","source_at":1800000000,"received_at":1800000002,"whale_usd":5100,"ranked_wallet_usd":25,"sports_probability":0.64}
```

Use Unix seconds for source and first receipt. Only observations received by decision time and sourced within 120 seconds qualify. Values mean net accumulated dollars, net buying by wallets ranked at observation time, and de-vigged consensus probability. Thresholds are $5,000, positive buying and two points above ask respectively. The importer cannot verify provenance. Do not substitute later wallet rankings, trade timestamps for receipt times or post-event estimates.

### Paper controls and upgrades

Back up each existing database with `python3 main.py paper backup --db paper.sqlite3 --out backup.sqlite3` before deploying. Opening a paper ledger adds versioned audit and retry tables without rewriting historical trades. The account guard runs inside the transaction for every otherwise eligible paper or lab fill. It uses realized equity, UTC daily results, consecutive losing settlement batches and open cost. Existing cash and position caps also apply. The default risk guard rejects metadata older than 60 seconds. Inspect `fill_checks` for state, applied thresholds and decisions. Stateless replays and standalone shadow trials never debit an account.

Copy `tracker.settings.example.json` to `tracker.settings.json` and set `TRACKER_SETTINGS` to its absolute path to customize the guard, freshness threshold and bootstrap draws. With the example settings, creating `STOP_PAPER` in the runner's working directory blocks new account fills. Restart after changing JSON. Mount settings and switch files explicitly for containers. Forecast failures rotate through bounded retries with exponential backoff. NBA simulations schedule quote checks concurrently and record latency and failure reasons in `trial_log`.

### Development checks

```sh
python3 -m pip install -r requirements-dev.txt
ruff check .
mypy
python3 -m unittest discover -s tests
docker compose --profile '*' config --quiet
docker build -t tracker:ci .
docker run --rm tracker:ci python dashboard.py --performance
```

The new packages separate configuration and migrations, data loading, strategy rules, account execution checks and analytics. Ruff checks syntax and undefined names repository-wide. Mypy checks the new packages. Older root modules retain their import paths.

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
python3 main.py paper evaluate                      # sample + settle + report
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

## v0.5 — measurement first, gates, no-signal allowed

Design rule (from external redesign reviews): **log and measure before
believing any signal.** Complexity without calibration is decoration.

- **`pick` v2 EV gates**: uncalibrated heuristic probability = entry + 50%-shrunk
  momentum/whale edge − half-spread − 1pt costs. All deterministic gates must
  pass (score ≥60, heuristic EV ≥3% after assumed buffers, spread ≤0.03, liquidity ≥$50k,
  volume ≥$100k, |1h move| ≤15pts — no chasing, entry 10–85¢, resolution
  rules fields present) or the output is **NO TRADE** with the failed gates
  listed and stake $0. No signal is a valid signal.
- **`paper`**: SQLite ledger of both candidates and NO_TRADE decisions, with
  verified identity, depth-based hypothetical fills and explicit resolution.
  Old JSONL observations import without fabricated fills; see below.
  The 100 independent settled-event milestone is a data-collection minimum,
  **not evidence of positive expected value**.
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

### Paper research workflow (v0.5)

```bash
python3 main.py coverage --limit 200 --json
python3 main.py paper log --bankroll 100 --latency-seconds 5
python3 main.py paper run --bankroll 100 --limit 100 --interval-seconds 60 --max-candidates 3
# optional finite test: append --cycles 2
python3 main.py paper sample
python3 main.py paper settle
python3 main.py paper report --json
python3 main.py paper validate --json
python3 main.py paper forecast --json   # separate no-stake forecast validation
python3 main.py paper export --out paper_report.csv
python3 main.py lanes --wallet 0x... --db paper.sqlite3 --json
```

- SQLite (`paper.sqlite3`) is authoritative. `paper_log.jsonl` is a
  compatibility mirror; previous JSONL files import as observations only.
  Use `--db other.sqlite3 --file other.jsonl` to isolate experiments. The
  paper bankroll is fixed at initialization; use a separate database to reset.
- `paper run` targets one scan per minute by default, samples open positions,
  checks explicit resolution each cycle, and logs all scored candidates and
  blockers in `scan_runs`. It ranks only gate-passing audited candidates,
  with up to three distinct events per cycle, fresh metadata (180 seconds),
  and deduplicated large-trade prints from the preceding five minutes.
  It has no overlapping cycles, bounded parallel reads, and retries with
  backoff; long requests can make cycles slower. Use `--cycles` to stop after
  a finite number or Ctrl+C to stop the foreground process. No permanent
  hosted daemon is installed. A scan is not a trade; an independent settled
  event is the validation unit. At one-minute cadence the narrow 1m markout
  window can still be missed due to execution delay and API latency.
- A separate shadow forecast ledger freezes at most one forecast per underlying
  event and strategy, including no-trade outcomes. A second shadow cohort uses
  validated live books: midpoint baseline, microprice experiment, 2-point
  depth imbalance. Neither shadow cohort can place or simulate orders. It
  checks final payouts in batches, measures Brier and log loss, and reports
  paired event-bootstrap confidence intervals and chronological holdout
  shrinkage diagnostics. See [RESEARCH.md](RESEARCH.md).
- The multi-event cohort uses the same **uncalibrated** probability formula;
  its different selection rules are versioned and reported separately.
  Per-fill cap remains 2% of initial bankroll, total open cost is capped at
  10%, and each event can have only one simulated fill per ledger. The actual
  post-latency book spread must be <= 3 price points. No gates are relaxed
  to force paper fills. No real orders are ever submitted.
- Fills consume displayed ask levels at a fresh quote received after a modeled
  delay. They enforce a price ceiling, minimum order threshold, fee-inclusive
  budget, one fill per event, and the 2% initial-bankroll
  cap. A signal with missing rules, asset identity, fresh quote, or verified
  fee status fails closed. If the market specifies a supported exponent-1
  taker fee schedule, the simulator uses shares × rate × price × (1 − price),
  rounded to five decimals at each displayed price level. Unknown or unsupported
  schedules require an explicitly labeled flat-bps stress assumption (`--fee-bps`).
  Actual matching and fee rounding can differ within an aggregated price level.
  Source and receipt times are logged. Displayed liquidity is not
  guaranteed to fill in reality, and polling misses intermediate moves.
- Settlement requires an explicitly resolved token with a matching identity
  and final payout. Prices at 0.99 or 0.01 do not imply resolution. +10/-7
  point levels remain logged heuristic annotations, **not simulated stop
  executions**; the primary P&L cohort is buy-and-hold-to-resolution.
- Report: realized P&L, ROI on settled costs, win rate, cash, realized-only
  drawdown, Brier scores against the logged Gamma price proxy, calibration
  buckets, 1m/5m/1h/24h quote windows and scheduled pre-event snapshots.
  Average executable markout values consume available bid depth; insufficient
  depth stays missing. Pre-event is a close proxy, not verified true CLV.
  No backfilling missing windows. Open-position risk is not captured by
  realized-only drawdown.
- Coverage audits only the scanned market sample: identity, rules/source
  fields, status, timestamp and prices, not exhaustive coverage or semantic
  adjudication. Every scan stores heuristic scores and audit findings.
- Wallet pages are cursor-paginated/deduplicated with a bounded scan;
  net shares and gross buy/sell flow reflect observed trades, not full
  account positions, transfers, hedges or profitability. Optional delayed
  quote replay makes comparisons only when an actual quote is recorded in
  the target window. The old assumed-drift simulation remains explicitly
  labeled a stress scenario. No leaderboard rank constitutes an edge.

### Next milestones (not built yet)

1. Run prospective collection; verify API contracts and monitor data gaps.
   Freeze model version, split by time and underlying event, hold out a future
   period; count independent resolved events, not log lines. Report intervals
   for Brier skill, ROI, and CLV, with event-level bootstrap and category slices.
2. Capture true pre-close quotes and rules changes via resilient websocket
   ingestion, reconstruct books with sequence/gap handling, and add marked
   equity drawdown and a separate executable exit-simulation cohort.
3. Record wallet first-seen times, complete position/transfer/settlement
   accounting, and prospective delayed follower fills. Freeze wallet selection
   before testing; compare against market-price baseline and matched controls.
4. Build walk-forward replay with execution stress, chronological train/
   calibration/test folds, independent event grouping, and feature ablations.
   Do not tune repeatedly on the same holdout or treat 100 observations as
   proof of profitability.
5. Dashboard/alerts and data product; no real-money order submission in
   this repository. AI summaries are not independent market probabilities.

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
Data `data-api.polymarket.com/v2/leaderboard`, `/v2/trades`,
`/v2/tokens`; CLOB `clob.polymarket.com/book` (public GET only). Respect rate limits;
poll no faster than ~30-60s.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

MIT License.

## v0.6: Optional real-time research and resilient hosting

Install the optional streaming transport only if using the public stream:
```bash
python -m pip install -r requirements-stream.txt
python main.py paper stream --limit 60 --stream-assets 12 --stream-seconds 120 --sample-seconds 3
python main.py paper stream-report --json
python main.py paper health --json
python main.py paper backup --out backup-2026-12-27.sqlite3
```

The stream requires numbered snapshots, validates per-asset publisher epoch,
sequence and reported best prices, invalidates on gaps/inconsistency, and
rate-limits resubscriptions. Stale/empty/crossed books are not sampled. Reports
compare microprice vs persistence of midpoint at 15s/1m/5m using actual later
quotes, one first matched pair per distinct event. They are no-stake forecasts,
not simulated trade returns. REST remains authoritative for simulated fills.

For a host with Docker Compose installed:
```bash
docker compose up -d --build
docker compose --profile stream up -d --build
docker compose logs -f paper
docker compose exec paper python main.py paper health --db /data/paper.sqlite3 --file /data/paper_log.jsonl
docker compose stop
```
The named volume persists across ordinary restarts. Never use `down --volumes`
unless you intend to delete the ledger. The streaming service refreshes its
fixed cohort at each 15-minute process restart. Health checks report stale
data; Docker's restart policy restarts processes on exit, not merely on an
unhealthy status. Monitor disk usage and save periodic verified backups. The
container uses a non-root user, and no wallet/credentials are required.
Docker deployment files are provided, not verified against a running host.

## v0.7: Recorded execution replay and external probability benchmark

```bash
python main.py paper replay --stream-run 1 --replay-latency 5 --replay-horizon 15 --json
python main.py paper odds-compare --odds-file odds.csv --odds-max-age 120 --json
```

Replay uses recorded chronological quotes, one first signal per event, a
$2 independent-event notional budget, and fee stresses of 0/100/200 bps.
Missing exits remain unpriced; closed-only performance is not portfolio ROI.
The external comparison freezes no-stake forecasts for verified identical
two-way markets using fresh paired decimal odds from at least three declared
distinct ownership/feed groups. No external odds provider is bundled.

Use these CSV headers (one real paired quote per row):
```csv
condition_id,asset_id,opposing_asset_id,rules_hash,bookmaker,bookmaker_group,source_at,observed_at,decimal_odds_a,decimal_odds_b,match_verified
```
Asset order must match the audited market outcome order; use UTC timestamps
or epoch seconds and the exact audited rules hash. Set match_verified=true
only after manually verifying settlement terms, time, line, push/void
treatment and event identity. Group shared feed/ownership sources together.
Do not substitute synthetic data for live odds.

## v0.8: Preregistered future-only accuracy studies

```bash
python main.py paper study-start --study-strategy v0.5-book-microprice-shadow
python main.py paper study-report --study-strategy v0.5-book-microprice-shadow
```

Default: 30 days of enrollment, 30 days of settlement follow-up, raw forecast
versus midpoint. Use `--study-mode shrink` only when at least 100 prior binary
outcomes were verified before registration. One locked study per strategy
version; study reports withhold interim scores, including from the standard
forecast report. Keep running the separate paper collection process.
The final report is frozen after the deadline and counts unresolved, fractional,
and late payouts separately. A minimum of 100 binary events, 80% binary
coverage, and 14 observed UTC days is required before reporting positive
research evidence. A day-block bootstrap is exploratory, not proof of
independence or profitability. Do not restart or rename a strategy to
discard disappointing results.

## v0.9: Higher-activity paper research lab

The original conservative service is unchanged. Many active markets report a
$5 minimum notional, which cannot be filled with a $100 account capped at 2%
($2). The optional lab instead uses three **independent $500 virtual
accounts**, targets $6 including fees (1.2%), and enforces the existing 2%
per-fill/10% aggregate caps. It never submits an exchange order.

```bash
docker compose --profile stream --profile lab up -d --build
docker compose logs --tail 10 lab
docker compose exec lab python lab.py report --directory /data/lab
```

From a local Python shell:
```bash
python lab.py run --directory lab-data --limit 300 --interval 60
python lab.py report --directory lab-data
```

| Profile | Minimum modeled net EV |
|---|---:|
| Moderate momentum | 1.5% |
| Experimental momentum | 0.5% |
| No-edge control | None; market midpoint probability |

The control fixes side using a hash of event identity; it intentionally has
no positive-edge claim. Momentum profiles use the same untrained short-term
price change hypothesis on fresh data. All require exact identity/rule fields,
live two-sided books, spread <=3 points, known fee schedule and minimum order
constraints, later quotes after latency, and available cash. Event samples
are rotated; each account can fill each event only once. Open positions count
against exposure; P&L is realized only upon verified settlement. These are
different sampling policies, not matched-event comparative performance.
The lab is opt-in, and its databases use the existing persistent Docker
volume in a separate subdirectory. The conservative ledger is not moved.

## v0.10: Executable same-market pair arbitrage research

Opt-in separate public-data diagnostic, not a funded paper account. It
looks for complete two-outcome sets **within the same condition**, using
both live ask ladders, fee metadata, exact equal share sizes (25 shares
per leg), documented minimums, and a labeled $0.10 operational reserve.
It requires at least 1% projected net return on modeled entry costs.
Simulated orders are bounded by the signal prices, with independent
later quotes after at least 5s per leg (or longer market delay). A failed
second leg triggers a separate later bid-side unwind simulation. Unpriced
or interrupted exposure remains visible; no missing fills are invented.
Complete pairs are **unsettled projected value**, not realized redemption.

```bash
docker compose --profile stream --profile lab --profile arb up -d --build
docker compose logs --tail 10 arb-research
docker compose exec arb-research python arb_lab.py report --db /data/arb-lab.sqlite3
```

To run locally:
```bash
python arb_lab.py run --limit 300 --conditions 24 --interval 60
python arb_lab.py report
```

Each scan rotates at most 24 conditions, requests the two books in one
batch, requires a maximum 5-second source age and 2-second timestamp
skew, and deduplicates identical source quotes. At most one sequential
trial starts per scan by default. Up to three bounded rechecks are
allowed after the target latency. The separate journal records failed
and interrupted stages. Opportunity-run spans describe observed samples,
not continuous executable availability. No order calls, wallet, merge,
settlement, cross-market or negative-risk conversion are performed.

## v0.11: Smart Money wallet scoring research

Opt-in separate public-data diagnostic, not a funded paper account or live
trading bot. Scores observed wallets on measurable, copyable, realized-only
criteria with FIFO cost-basis accounting:

- **Net ROI / edge after fees**: uses market fee schedules when supplied and
  an explicit labeled flat taker fee fallback (`--fee-bps`, default `100` bps)
  otherwise.
- **Statistical confidence & shrinkage**: requires `--min-trades` (default 10)
  and `--min-conditions` (default 3 distinct markets) before ranking. Applies
  Empirical Bayes shrinkage toward 0% ROI (`n / (n + 10)`) and a 95% Wilson
  lower bound on condition-level win rate.
- **Consistency & recency**: penalizes concentration via normalized HHI across
  conditions, tracks active/positive UTC days, weights resolved conditions with
  exponential decay (30-day half-life), and flags wallets inactive for >90 days.
- **Drawdown & risk**: tracks realized equity-curve max drawdown separately
  from unsettled/open exposure (`unsettled_notional` and `open_risk_ratio`).
- **Copyability penalty**: penalizes extreme prices (`<5¢` or `>95¢`), modeled
  latency adverse drift (`--latency`, default `5s` at `0.002`/min), and live
  order-book depth/slippage when book checks are supplied.
- **Survivorship & settlement discipline**: retains all observed wallets
  (including losers, `insufficient_sample`, and `unverified`), excludes
  unsettled positions, fractional payouts, and unmatched pre-sample sells from
  realized ROI, and labels leaderboard-sourced discovery as inherently
  survivorship-biased.

```bash
docker compose --profile stream --profile lab --profile arb --profile smart-money up -d --build
docker compose logs --tail 10 smart-money
docker compose exec smart-money python smart_money.py report --db /data/smart-money.sqlite3
```

To run locally:
```bash
python3 smart_money.py run --limit 50 --trades-limit 500 --min-trades 10 --min-conditions 3 --copy-notional 25 --latency 5 --interval 60
python3 smart_money.py report --db smart-money.sqlite3
```

## v0.12: Independent sportsbook odds comparison

Opt-in separate public-data diagnostic (`PAPER_SPORTS_ODDS_DIAGNOSTIC`), not a
funded paper account or live trading bot. Compares executable Polymarket order
book asks (after spread, depth/slippage for `--notional`, and modeled fees)
against vig-free external sportsbook consensus probabilities:

- **Odds conversion & vig removal**: converts decimal, American, and fractional
  odds, then removes vig via multiplicative normalization and power method
  (reusing `odds.devig`) alongside Shin method comparison.
- **Strict consensus gates**: requires `--min-books` (default `2`) fresh quotes
  within `--max-odds-age` (default `120s`) and rejects dispersion >10 points.
- **Matching safeguards**: normalizes team names, handles home/away swaps,
  enforces a start-time proximity window, and rejects props/spreads/totals and
  generic Yes/No markets.
- **No fabrication & full logging**: reads The Odds API when `ODDS_API_KEY` is
  set (or recorded JSON via `--odds-file`); logs `no_api_key`, `STALE_ODDS`,
  `INSUFFICIENT_BOOKS`, `UNMATCHED`, `NON_MONEYLINE`, and `NO_EDGE` alongside
  `EDGE` to avoid selection bias.

```bash
docker compose --profile sports-odds up -d --build --no-deps sports-odds
docker compose logs --tail 10 sports-odds
docker compose exec sports-odds python sports_odds.py report --db /data/sports-odds.sqlite3
```

To run locally:
```bash
ODDS_API_KEY=... python3 sports_odds.py run --db sports-odds.sqlite3 --limit 200 --notional 25 --min-books 2 --max-odds-age 120 --min-edge 0.02 --fee-bps 100 --interval 60
python3 sports_odds.py report --db sports-odds.sqlite3
```
