# Second-Wave Ledger

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/TUHIN729/pump-dec15-01/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815/TUHIN729/pump-dec15-01/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-15-9d39e815)

A deterministic paper-trading bot for the make.fun pump.fun replay
competition (`agent-fun/replay/v2` protocol, 10 SOL paper capital, ranked by
net PnL on an unseen six-hour window). Paper money only; no real funds are
traded and the bot makes no network calls.

## Strategy

Most freshly created bonding-curve coins die within minutes: the creator and
the first snipers sell into whatever demand shows up and the curve empties.
The coins that keep going share a visible signature once they are a little
way up the curve — many *different* buyers keep arriving, buy volume stays
well ahead of sell volume, and the real SOL reserve is already deep enough
that the coin has survived its first dump.

This bot never buys a launch. It waits for that "second wave" and trades
each mint at most once, in one of two lanes:

- **Quality lane.** Strict gates: coin age 140–10,000 slots, real reserve
  10–60 SOL, price 2–6× the fresh-curve price and within 25% of its peak,
  and over the last 420 slots at least 6 distinct non-creator buyers, at
  least 8 buys, at least 1.5 SOL of buying, buy volume at least 3.5× sell
  volume, no single buyer over half the buy volume, and momentum over 280
  slots between +4% and +85% (discovered, not vertical). Stake is 92% of the
  per-order cap (1% of real reserve), capped at 0.50 SOL, so deeper coins
  automatically get bigger stakes.
- **Pacing lane.** The guardrails require round trips on at least 20
  distinct coins in six hours, which strict gates alone may not reach. If
  completed-plus-open round trips fall behind one per 3,200 slots (capped
  at 26), the bot takes additional small trades (≤0.04 SOL) under looser
  gates. Late in the window, if the guardrail is still out of reach, those
  gates loosen further rather than finish below 20 coins.

Exits are mechanical: +25% take-profit, −10% stop-loss, a trailing stop
(armed at +14%, 9% gap), a 2,100-slot time stop, and a staleness exit when a
coin stops trading. Buy orders carry 12% slippage tolerance (a fill far
above the decision price is a different trade); sell orders carry full
tolerance because failing to exit is the expensive outcome. Rejected orders
still cost their transaction fee, so buy attempts per coin are capped at
two and spaced out, and sell retries are spaced too.

Everything is a pure function of the batches received — no clock, no files,
no randomness — so two executions on the same data are byte-identical.

## Local results (dev window, own simulator)

`tools/sim.py` replays the kit's dev dataset with the published rules:
2-slot latency, 125 bps fee per side, 0.000105 SOL per order, 1%-of-reserve
order cap, 5 open positions, constant-product fills.

| Slice | Net PnL (SOL) | Distinct round trips | Max drawdown |
| --- | ---: | ---: | ---: |
| Full dev window (~24 h) | +0.263 | 40 | 1.3% |
| Quarter 1 (~6 h) | +0.095 | 23 | 1.3% |
| Quarter 2 (~6 h) | +0.044 | 23 | 0.5% |
| Quarter 3 (~6 h) | +0.092 | 24 | 0.5% |
| Quarter 4 (~6 h) | −0.007 | 24 | 1.1% |
| Full window, 2× trading fees | +0.110 | 40 | 1.8% |

Every ~6-hour quarter clears the 20-distinct-coin guardrail with room to
spare, and PnL stays positive with the top 3 coins removed on the full
window (+0.061 SOL). These are in-sample dev numbers from an approximate
simulator, not a forecast for the final window; see `DOSSIER.md` for how
parameters were chosen and stress-checked.

## Run

The grader runs the entrypoint directly; it speaks newline-delimited JSON
on stdin/stdout (`hello`, then one `batch` per slot, one `reply` per batch):

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

Replay it locally against a downloaded kit:

```sh
python3 tools/sim.py <kit-dir>                 # full dev window
python3 tools/sim.py <kit-dir> --slice 0 0.25  # first quarter (~6 h)
python3 tools/sim.py <kit-dir> --fee-mult 2    # double-fee stress
```

Python 3 standard library only; nothing to install.

## Layout

- `main.py` — the bot (self-contained; strategy and protocol handling).
- `tools/sim.py` — local replay simulator used for the numbers above.
- `DOSSIER.md` — parameter choices, robustness checks, and caveats.
- `LICENSE` — MIT.
