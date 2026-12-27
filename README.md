# Polymarket Tracker

A small, read-only Python CLI that uses Polymarket's public Gamma and Data APIs
(no account, no API key, no trading) to:

- list the top markets by 24-hour volume, with Yes prices
- show the trader leaderboard by realized PnL or volume (day / week / month / all)
- search markets and events by keyword

Built as a learning / open-source project. Not financial advice. Past PnL does
not predict future results, and leaderboard traders can lose money too.

## Run

Requires Python 3.10+. No dependencies (standard library only).

```bash
python3 main.py --help
python3 main.py markets --limit 10
python3 main.py leaderboard --period month --limit 10
python3 main.py leaderboard --period week --sort VOLUME --category sports
python3 main.py search bitcoin
python3 main.py markets --json   # raw JSON for piping into other tools
```

## APIs used

- Gamma API: `https://gamma-api.polymarket.com/markets`, `/public-search`
- Data API v2: `https://data-api.polymarket.com/v2/leaderboard`

Both are public and read-only. Respect Polymarket's rate limits.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## Roadmap

- Watchlist of traders with position/activity lookup
- CSV export and daily snapshots
- Alerts when a tracked trader opens a large position

## License

MIT
