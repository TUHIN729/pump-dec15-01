# Dossier — Second-Wave Ledger

Build notes for the pump.fun 6H paper sprint entry. All numbers come from
`tools/sim.py`, an approximate local replay of the kit dev dataset
(128,058 events, 1,222 coins, ~24 h) using the published rules: 10 SOL
capital, max 5 open positions, buys capped at 1% of real reserve, 2-slot
latency, 125 bps fee per side, 0.000105 SOL transaction fee per order sent,
constant-product fills against the latest known reserves, harness-style
closes for completed curves and at end of data.

## What the dev data looks like

- Median coin: 14 trades, 7 distinct buyers, max real reserve 4.6 SOL.
  Only 163 of 1,222 coins ever reach 20 SOL of real reserve; 38 reach ~85
  SOL (completion). Most launches are dead on arrival, which is why the bot
  never buys a launch and waits for a proven second wave.
- Slot rate in the dev data is ~4.7 slots/second, so a six-hour final
  window is roughly 100k slots. Ages/windows in the bot are slot-based.

## How the strategy got here

1. **First version** (loose second-wave gates, ratio ≥2.2, +32%/−14%
   exits): −0.50 SOL on the full dev window over 90 round trips. Worse, an
   early bug — sell orders with 35% slippage tolerance on drained curves
   being rejected and retried every batch — burned ~0.49 SOL in
   transaction fees before the fix (full sell tolerance, capped/spaced
   retries). Lesson baked into the final bot: rejections are not free.
2. **One-knob sweeps** showed the strongest signals were buy/sell volume
   dominance (ratio 2.2 → 3–4 moved PnL from −0.50 to ≈0), deeper reserves
   and higher price multiples (survivors, not launches), and quicker exits
   than +32%/−14%. Buying at launch (min age 0) was much worse (−0.98);
   late-stage/graduation momentum (3–15×, 20–82 SOL) was much worse too
   (−1.29). Partial take-profits and flow-flip exits were tested and
   removed — both hurt.
3. **Guardrail arithmetic** forced the two-lane design: strict quality
   gates fire only ~37 times in 24 h (~9 per 6 h), below the
   20-distinct-coin minimum. The pacing lane adds small (≤0.04 SOL) trades
   under looser gates only while round trips are behind pace, so the
   guardrail is met by construction rather than by loosening the trades
   that carry the PnL.
4. **Final parameters** were picked as round values in flat regions of the
   sweeps, not at spike maxima: reverting any single tuned knob (ratio,
   take-profit, peak-drawdown gate, creator-sell guard, pacing rate,
   filler size) keeps full-window PnL between +0.18 and +0.34 SOL.

## Final numbers

| Slice | Net PnL (SOL) | Distinct round trips | Max drawdown | Fills | Rejected |
| --- | ---: | ---: | ---: | ---: | ---: |
| Full dev (~24 h) | +0.263 | 40 | 1.3% | 80 | 0 |
| Quarter 1 (~6 h) | +0.095 | 23 | 1.3% | 46 | 0 |
| Quarter 2 (~6 h) | +0.044 | 23 | 0.5% | 46 | 0 |
| Quarter 3 (~6 h) | +0.092 | 24 | 0.5% | 48 | 0 |
| Quarter 4 (~6 h) | −0.007 | 24 | 1.1% | 48 | 1 |
| Half 1 / Half 2 | +0.159 / +0.165 | 28 / 32 | 1.3% / 1.0% | — | — |
| Full, 2× fees | +0.110 | 40 | 1.8% | — | — |

- PnL without the top 3 coins: +0.061 SOL (full window) — not carried by
  one winner, though per-quarter it is negative, so the edge is thin.
- Drawdown is far inside the 50% guardrail in every slice; deployed
  capital is at most ~5 × 0.5 SOL of the 10 SOL, usually much less because
  the 1%-of-reserve cap binds before the 0.50 SOL ceiling.
- Determinism checked: two runs of `main.py` over the same synthetic
  hello/batch/done stream produce byte-identical replies.

## Caveats

- The simulator approximates the house harness (fill timing within the
  execution slot, failed-transaction charges, and mark handling may differ
  in detail). Treat dev PnL as directional, not exact.
- Parameters were selected on the same dev window reported here; the
  quarter/half/2×-fee slices and knob-reversion checks are the guard
  against overfitting, but the final six hours are unseen and one of four
  dev quarters was slightly negative.
- If the final window's slot rate differs materially from the dev data,
  slot-based ages and the pacing lane scale with it; the emergency
  loosening after 65k slots protects the 20-coin guardrail in that case.
