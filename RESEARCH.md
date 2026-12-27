# Prospective validation protocol (v0.5)

## What this is

A public-data, paper-only research tool; no credentials, signing, order routes,
or real execution. Faster sampling increases observations, not independence or
edge. Price movement, whale size, market volume, a low spread, book pressure,
and a high heuristic score do not establish a profitable signal.

## Live observation and execution

* Target one non-overlapping scan every 60 seconds. Request market pages of up
  to 100 and deduplicate condition IDs. Offset pages can shift with live volume;
  the resulting sample is not exhaustive. Freeze the actual observed sample,
  scores, blockers, and timestamps. Log failures as failures, not zero movement.
* Gate the legacy momentum hypothesis on a 180-second metadata threshold, rules
  and outcome mapping, existing EV/liquidity/volume/spread thresholds, and fresh
  deduplicated whale prints. Restrict to distinct events. A validated book is
  independently required after a modeled delay; no midpoint fill. Use actual
  ask depth, tick price cap, min share/notional, and cash remaining.
* Max 2% initial simulated bankroll each fill, max 10% currently committed
  capital, one fill ever per underlying event. No retries that invent a fill
  in the absence of a fresh quote. No maker queue or rebate claims.
* For fee-enabled markets, documented per-share taker fee is
  `rate * price * (1-price)` when a market supplies the supported exponent-1
  schedule. Round per displayed level to five decimals, charge the cost on
  simulated buys/sells, and label unsupported/override assumptions. Actual
  exchange match sizes and rounding can differ from aggregated levels.
* Signals and markouts use source and receipt timestamps. Observed quote data
  does not prove a fill could have occurred. Quote volume can disappear.
  The model does not simulate queue placement, cancels between polls, funding,
  maker fills, or automated profit-taking/stops.

## Predictive validation distinct from fill performance

* Freeze the first audited forecast for each event and strategy, selecting by
  volume order rather than whether the forecast wins or trades. Record no-stake
  forecasts separately from hypothetical transactions. Verify only explicit
  matching settlement records. Exclude fractional payouts from binary scoring.
* Gamma price-proxy baseline for the legacy momentum cohort. For the live-book
  cohort use midpoint `(bid+ask)/2`; experimental microprice
  `(ask*bid_qty+bid*ask_qty)/(bid_qty+ask_qty)`; also store depth imbalance
  `(bid_depth-ask_depth)/(bid_depth+ask_depth)` within two price points of best
  quotes. Microprice is a short-horizon order-flow proxy; treating it as an
  event-resolution probability is deliberately a hypothesis, not established.
* Report Brier = mean((p-y)^2), log loss = mean(-y log(p)-(1-y)log(1-p)),
  Brier skill = 1 - Brier_model/Brier_baseline. A paired event bootstrap gives a
  descriptive 95% interval of the difference; correlated underlying events may
  still invalidate independence. Reliability bins report counts and outcomes.
* Chronological diagnostic holds out the last 30% of all frozen forecast event
  times. Only labels verified before the test boundary can train. Fixed shrinkage
  grid: p = baseline + alpha*(model-baseline), alpha in {0,.25,.5,.75,1}; minimum
  50 prior resolved events and 30 later binary events. Never automatically
  deploy alpha. A moving split is a diagnostic, not a permanent untouched final
  holdout; freeze a future evaluation window before changing hypotheses.
* 100 distinct settled paper fill events is only an initial milestone. Shadow
  forecasts and repeated observations are not counted toward it. Compare
  calibration, after-fee P&L, drawdown and markout with confidence intervals,
  by category, price band, time-to-event and source quality. Realized-only
  drawdown misses open-position risk. Avoid choosing the winning wallet or
  strategy after seeing the test data.

## Next research experiments, not implemented

* Streaming connector: subscribe to public market channel; 10s text PING,
  track per-asset epoch and sequence, replace with snapshot, invalidate on
  gaps, disconnects or epoch changes. Do not use stale reconstructed books.
  REST data remains the authoritative snapshot for current paper fills.
* Pre-register feature ablations for market baseline, momentum, depth pressure,
  and wallet flow. Add strictly as-of news first-seen/source-publication/
  ingestion timestamps. Compare matched controls and latency-stressed results.
* Add anchored and rolling forward splits with event-family grouping, locked
  out-of-time final test, proper scoring, sharpness/reliability, and uncertainty.
  For sports, matched external de-vigged odds and verified exact rules are
  necessary to test market-relative predictive value.
* Real closing-line sampling requires verified actual event close/time and
  price, not current price or scheduled start. Side and rule changes must be
  tracked explicitly. Paper markout is not realized trading P&L.

## Sources

- Polymarket market details: https://docs.polymarket.com/market-data/market-details
- Official fee formula and rounding: https://docs.polymarket.com/trading/fees
- Public book batch endpoint: https://docs.polymarket.com/api-reference/market-data/get-order-books-request-body
- Settlement/token analytics: https://docs.polymarket.com/market-data/public-analytics
- Stream sequencing and reconnect guidance: https://docs.polymarket.com/market-data/realtime-data
- Martin et al., *Optimal probabilistic forecasts: When do they work?* (2022), https://doi.org/10.1016/j.ijforecast.2021.05.008

## v0.6 streaming research

A numbered public market-feed snapshot anchors each asset's order book.
Contiguous deltas are applied independently per outcome. Snapshot/epoch gaps,
missing sequence, source timestamp regression, and reported best-price
mismatches invalidate that book until a fresh snapshot is received. The
collector captures fresh observed state, not every wire event; it does not
use reconstructed books for fills. Comparisons across invalidation/resync
segments are excluded. See the official stream sequence/recovery guidance
linked above. High resubscription rates indicate data-integrity limitations
that require investigation rather than weakening checks.

## v0.7 execution replay and external benchmark

The replay is a diagnostic, not an independent trained model: it compares
first qualifying quote control against fixed bid-depth imbalance >= 0.60.
Entry uses the first later quote after latency; the exit clock starts at that
entry, with no interpolation, same-segment only, full quoted-depth liquidation.
Orders exceeding the signal ask by more than one cent are rejected. Report
non-entry and missing-exit categories, with unpriced exposure separately.
Fee/minimum-order stress assumptions are not verified historical fees or
actual fills. Small captured cohorts cannot establish edge.

For external two-way decimal odds, compute q_i=1/odds_i and normalize by
q_a+q_b. The power method solves q_a^k+q_b^k=1; compare both methods.
Freeze the median of at least three fresh declared source groups; reject
overround outside 0–20%, group dispersion >10 percentage points, identity
mismatches and stale/future timestamps. This is a shadow probability
benchmark, not a trading signal. Group independence and exact settlement
matching require operator audit. See Clarke et al. (2017), "Adjusting
Bookmaker's Odds to Allow for Overround", doi:10.11648/j.ajss.20170506.12.

## v0.8 preregistered future-only study

Choose the fixed strategy version, entry window, settlement deadline, and
raw/shrink mode before new observations. Shrinkage uses a five-point grid
and only pre-registration verified labels (at least 100) to choose alpha:
p' = midpoint + alpha * (model - midpoint). Persist the protocol, timestamps,
training hash, alpha and primary metric; SQLite constraints reject ordinary
modification/deletion of the study and frozen forecasts. This is local
integrity, not tamper-proof storage. Final scoring includes only binary
labels verified before the locked deadline. Enrollment includes every
frozen forecast in the interval, regardless of whether it resolved.
The primary statistic is the paired Brier loss difference, with an
exploratory UTC-day cluster bootstrap of 2,000 resamples. Minimum cohort
requirements are 100 verified binary events, 80% of enrolled forecasts,
and 14 observed UTC days. These are engineering gates, not statistical
power guarantees. Positive evidence requires the upper interval bound
below zero. Correlated cross-day events and multiple tested strategies
still limit inference. Report missing/late/fractional outcomes, coverage,
and cohort hash, and persist the final result without recomputation.
No automatic trade promotion. Do not tune on direct database access or
public outcomes during the study. A paper P&L study still needs separate
fee-aware execution and verified settlement.

## v0.9 parallel paper portfolio experiment

Official market-details documentation identifies Gamma orderMinSize as a
minimum USDC order notional; the public book's min_order_size is the
minimum share quantity. Both checks are enforced. On the observed live
sample many markets specify 5 USDC and 5 shares; the old $2 cap cannot
meet that notional. Use $500 virtual starting equity per isolated profile,
target 1.2% (up to $6), with the existing 2% per-fill and 10% open cost
caps. No deposits or exchange order endpoints are involved.

Moderate and experimental use fixed p = midpoint + 0.5 * abs(1h change)
minus one point (clamped at .99), with metadata age <=180 seconds,
absolute change 0.5–15 points and pre-entry executable fee-aware EV
thresholds 1.5% and 0.5%; enforce thresholds again after the delayed
quote and actual modeled fee/depth cost. This is an uncalibrated
hypothesis, not a probability model established by data. The no-edge
control uses midpoint probability and a deterministic event hash side,
so may have explicitly negative modeled EV. It has broader eligibility
than the momentum profiles and is not a matched-event comparison.

Source: https://docs.polymarket.com/market-data/market-details
and https://docs.polymarket.com/trading/place-orders (minimum order
notional and shares respectively). Neither increased activity nor
positive in-sample P&L proves edge.

## v0.10 same-condition paired-outcome execution study

Polymarket's positions documentation describes one complete complementary
pair as backed by one unit of collateral. Simulate the simplest case:
same audited condition and identical shares on both outcome books. At a
fixed quantity of 25 shares, walk the top 20 ask levels on each side and
require both documented notional/share minimums and a known fee model.
Projected net = quantity - fee-inclusive combined purchase costs - $0.10
assumed operational reserve. Require projected net >= 1% of cost.
The reserve is a stress assumption, not a quote for onchain fees. Use
strict source-time and pair-skew validation; no quote interpolation.
Reject price deterioration beyond the original caps. First leg uses
the first outcome in audited order, only after both delayed quotes still
pass. Second leg uses a genuinely later quote and verifies the actual
first-leg cost against the new second-leg cost. A failed second leg
requires a separate later fresh bid-side full-depth liquidation; failed
unwind leaves the exact first-leg cost unpriced. Ledger commits precede
each next simulated step. A successful pair still needs real redemption
or verified complementary settlement, neither of which is simulated
as an observed realization.

Trials are independent diagnostics, not capital-constrained portfolio
returns. Identical snapshots deduplicate; repeated opportunities on the
same condition across distinct timestamps are not independent events.
Sampled opportunity-run span is an observation interval, not proof of
persistence. The top-volume rotating sample can miss fast or thin
markets. Displayed depth does not guarantee actual execution.

Source: https://docs.polymarket.com/concepts/positions-tokens
and https://docs.polymarket.com/trading/place-orders.
