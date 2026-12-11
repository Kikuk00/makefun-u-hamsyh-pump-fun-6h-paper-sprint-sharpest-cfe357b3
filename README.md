# Pump.fun 6h Paper Sprint: Sharpest Trading Bot Wins

[![makefun](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3.svg)](https://make.fun/c/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3)
![rank](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/Kikuk00/makefun-u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/rank.svg)
![reward](https://make.fun/badge/u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/Kikuk00/makefun-u-hamsyh-pump-fun-6h-paper-sprint-sharpest-cfe357b3/reward.svg)

A selective momentum-scalp bot for the pumpfun-replay/v2 paper-trading
harness (Python 3.13, standard library only; `vendor/makefun_bot.py` is the
kit's unmodified Python shim).

## Strategy

Most fresh pump.fun coins die, so the bot only buys a coin when its early
tape shows broad, heavy net buying that has not already run away:

- **Signal** (within 300 slots of create): at least 9 SOL of cumulative net
  buy flow from at least 40 distinct wallets, latest trade a buy, price at
  most 1.75x the create price, and at least an 8% pullback from the peak
  price since create — it buys strength on a dip, never the vertical chase.
  The create price is read from the CreateEvent's own reserves, since a
  whole pump can land inside the create slot.
- **Size**: 0.03 SOL per trade (further capped by the harness at 1% of real
  reserves), at most 5 open positions, one entry per coin. Small stakes over
  many coins keep drawdown tiny on a tape where per-trade expectancy is thin
  and round-trip friction is ~2.5% in fees plus two tx fees.
- **Exits** (value terms, net of fees): stop loss at 94% of cost, a trailing
  stop that arms at 102% of cost and exits on a 2% pullback from peak value,
  or a 600-slot max hold. No fixed take-profit — winners are ridden briefly,
  losers cut fast.
- **Guardrails**: the signal normally trades well over 20 coins in 6 hours.
  If the window is quiet and the coin count lags the pace a 6h window needs,
  entry relaxes to a weaker signal at the 0.01 SOL minimum stake (probe
  mode), with a last-resort relaxation late in the window, so the
  20-coin / 0.01 SOL round-trip bar is met without betting size on weak
  coins. Drawdown stays far below the 50% cap.

Deterministic: no clock, no environment, no randomness — the two graded
executions produce byte-identical action logs.

## Dev-window backtest

On the kit's 24h dev dataset with a local port of the harness market model
(2-slot latency, 125 bps/side fees, tx fees, failed-tx draw): about
+0.009 SOL over 24h across 51 coins (max drawdown ~0.3%), with the four 6h
slices at roughly -0.001 / -0.007 / +0.032 / -0.010 SOL and 26-29 coins per
slice — small losses in quiet slices, a real gain when the tape runs, and
the guardrails met in every slice.
