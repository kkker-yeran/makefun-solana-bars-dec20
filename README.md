# Hourly Solana paper-trading bot — trend-gated momentum, volatility targeting

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/kkker-yeran/makefun-solana-bars-dec20/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/kkker-yeran/makefun-solana-bars-dec20/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

Deterministic `bars-replay/v1` bot: $10,000 paper capital, seven Solana
assets, hourly bars replayed after close, long-only, no leverage.
Standard library only, no clock / environment / randomness:
newline-delimited JSON on stdin/stdout — one `hello`, then `batch`
messages answered with exactly one `reply` each, then `done`.
The benchmark is buy-and-hold, so the edge comes from *when* to be
invested and *which* names to hold.

## Strategy

**Signal.** Each symbol is scored on volatility-normalised 3h/8h/24h log
returns (8h leg heaviest), an EMA(8) vs EMA(21) trend term, and a 24h
Donchian breakout bonus (close at/near the 24h high). An exhaustion
penalty (>78% of the last 14 hourly moves up) fades entries that are
already vertical, where the next hour's expected value is poor after fees.

**Eligibility gate.** Positive 8h return, price above EMA(21), 3h return
no worse than −0.8%. Names merely bouncing inside a downtrend never enter
the book — in a falling tape the bot holds cash, which is precisely how
it beats buy-and-hold.

**Exposure.** Regime base from median 8h return + breadth (98% broad
advance, 75% mild advance, 25% mild decline, 0% broad decline), then
volatility-targeted: scaled by target-vol ÷ median realised hourly vol
(clamped 0.35–1.0), so the same signal risks less when ranges blow out.

**Portfolio.** Top 5 eligible names, weighted by score ÷ realised vol,
capped at 20% each (harness cap 25%); a single qualifying name halves
exposure. Rebalance at most every 4 bars, only ≥7% of equity from
target, 6-bar per-symbol cooldown — fees are not churned away. Buys are
capped at cash on hand (same-reply sells don't fund buys).

**Risk exits (every bar, outside the rebalance clock):** −3% from average
cost or −3.2% below peak close since entry sells in full and bars
re-entry for 10 bars. A 9% portfolio drawdown flattens the book and
pauses new risk for 24 bars (guardrail is 25%).

**Guardrails.** Warm-up bars build history only; cold starts wait for four
closes. From scored bar 18, if fewer than 8 fills have landed, small
3%-of-equity toggles in the most liquid name guarantee the 8-trade minimum.

## Run

```sh
python3 main.py   # speaks NDJSON on stdin/stdout
```
