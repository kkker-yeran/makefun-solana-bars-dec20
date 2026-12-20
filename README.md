# Hourly Solana paper-trading bot — trend-gated momentum, volatility targeting

[![make.fun · u-vinzsenzo-hourly-solana-trading-5475075b](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![rank](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/kkker-yeran/makefun-solana-bars-dec20/rank.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)
[![reward](https://make.fun/badge/u-vinzsenzo-hourly-solana-trading-5475075b/kkker-yeran/makefun-solana-bars-dec20/reward.svg)](https://make.fun/bounty/u-vinzsenzo-hourly-solana-trading-5475075b?utm_source=github&utm_medium=readme&utm_campaign=u-vinzsenzo-hourly-solana-trading-5475075b)

Deterministic `bars-replay/v1` bot (stdlib only, long-only, no leverage):
NDJSON `hello`/`batch`→one `reply` each/`done` on stdin/stdout.
Signal: vol-normalised 3/8/24h momentum + EMA(8/21) trend + 24h breakout,
exhaustion penalty; gate: +8h return, above EMA(21), 3h ≥ −0.8%.
Regime/vol-targeted exposure, top-5 capped 20% each, 4-bar rebalance,
7% band, 6-bar cooldown, buys capped at cash on hand.
Risk: −3% cost / −3.2% trailing stops (10-bar re-entry bar), 9% drawdown halt (24 bars); from scored bar 18, 3% toggles guarantee ≥8 trades.
Run: `python3 main.py` — warm-up bars build history only; cold starts wait for four closes.
