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
python3 main.py markets --csv --out markets.csv     # CSV/JSON export (--json too)
python3 main.py whales --json --out whales.json
```

Watchlist config: copy `config.example.json` to `config.json`, edit keywords /
interval / threshold, then `python3 main.py watch`.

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

Gamma `gamma-api.polymarket.com/markets`, `/public-search`;
Data `data-api.polymarket.com/v2/leaderboard`, `/v2/trades`. Respect rate limits;
poll no faster than ~30-60s.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

MIT License.
