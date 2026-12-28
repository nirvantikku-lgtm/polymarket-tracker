# v0.15 sports forecast comparison

Run from the tracker root with Python 3.10+ and a separate local folder.

    mkdir -p "$HOME/TrackerResearch"
    python3 forward15.py scan --folder "$HOME/TrackerResearch"
    python3 forward15.py settle --folder "$HOME/TrackerResearch"
    python3 forward15.py report --folder "$HOME/TrackerResearch"

Repeat scan for new events and scheduled proxies. Each command runs once. No daemon, trades, deposits or portfolio writes. Save the sports-shadow-v015.sqlite3 file between runs. Report opens it read-only. No provider key is needed. For external comparisons add --odds-file PATH to scan, using the README v0.7 CSV format. Use fresh verified two-way quotes, identical line, event, outcome order, void, overtime and payout rules, and at least three genuinely distinct ownership/feed groups. The operator verifies these facts. Without such quotes the external sample remains empty. Quotes must already exist at enrollment. No historical backfill.

The first qualifying market per event from the top 200 by volume is frozen on outcome A. Requires gameStartTime, >5 minutes to scheduled start, a fresh two-sided book, spread <=3 points, midpoint 10–90 cents, metadata <=180 seconds and absolute hourly change >2 to 15 points. The two-point cutoff tests only positive uplift under the lab formula. This is a new sample, not a replay of lab eligibility. Momentum adds sign(change)*(0.5*abs(change)-0.01) to midpoint. Reversal subtracts that amount. The sportsbook forecast is the median normalized probability from odds.consensus. All comparisons use the same side and event. No claims about fillability.

A later scan can record the first midpoint in the final five scheduled minutes if identity, rules and schedule still match. This is a proxy, not actual closing price. Markets leaving the sample may lack observations. Settlement uses explicit token payouts. Only binary outcomes enter scoring. Lower Brier and log loss are better. Negative paired Brier differences favor the forecast. Intervals start at 30 events and ignore cross-event dependence. The exploratory expanding-window blend picks a weight from 0, .25, .5, .75, 1 using only 50+ earlier verified external outcomes. Compare it only with the matched walk_forward external row. Results are descriptive and do not account for transaction costs or demonstrate profitability.
