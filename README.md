# BTC scalp race — btc-race-4h-20261201-1000

A paper-trading bot for the make.fun 4-hour BTC scalp race on 1-minute bars
(Coinbase Wrapped BTC, $1,000 paper, long only, 1-bar fill latency).

## Strategy

The dev window's 1-minute bars are near-white-noise with a slow drift, so
short-horizon momentum chasing loses to the ~40 bps full-size round-trip
cost. This bot splits the job:

- **Core:** a slow dual-EMA trend filter (EMA 20 / EMA 48) with a wide
  20 bps hysteresis band. It holds the full cash while the trend is up, sits
  in cash while it is down, and only flips on a confirmed cross, so it rides
  the drift instead of churning. A wide stop-loss (150 bps vs cost) caps a
  crash, with a 60-bar re-entry lock after it fires. No take-profit: the
  trend is the profit.
- **Grid:** up to four small ($100, the minimum) slices that trade each
  ±12 bps move from the last traded price — sell a slice on a rise, buy one
  back on a fall. While the trend is up the slices come off a full core
  position; while it is down they are small scalp longs. A $100 slice round
  trip costs ~15 bps (about $0.15), and the grid keeps the bot trading in
  either regime, which is what the 20-trade guardrail counts. The inventory
  cap bounds how far the grid can run against the trend.

Deterministic integer math only: no clock, no network, no files, no
randomness. One order per reply at most.

## Verification (kit's published dev window, 1,440 bars)

Local replay with the kit's exact market model (fee 4 bps, slippage 2 bps,
constant-product impact vs the next bar's open depth, fills at the next
bar's open, flatten at the last close):

- Net PnL: **+$8.56** (dev gate is > $0)
- Trades: **201** (≈33 per 240-bar window; sliding 240-bar windows give
  min 22, median 35 — the race guardrail needs ≥ 20)
- Max drawdown: **1.71%** (guardrail is ≤ 25%)
- Deterministic: two runs produce byte-identical action logs.

## Run

Python 3.13, standard library only. The grader runs `python3 -P -s main.py`
with `PYTHONHASHSEED=0`; the bot speaks agent-fun/bars-replay/v1 over
stdin/stdout.
