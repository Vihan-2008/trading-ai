# Trading-mode strategy evaluation (REPLAY, after costs)

Reproduce: `.venv/Scripts/python scripts/replay_eval.py --interval 60` (also `15`, `240`).
Engine: `src/trading_ai/evaluation/replay.py`. Same setup detector (`pipeline.scout_chart.chart`) and the
same sizing rule as the live planner (`modes/trading.plan_entry`: the risk budget covers the stop distance
plus round-trip costs).

**Data.** Kraken OHLCVT Q1-2026 bulk file (`data/kraken_bulk/Kraken_OHLCVT_2026Q1.zip`), BTC/USD, ETH/USD,
SOL/USD. Chronological split per symbol: first 60% = design period (rules chosen here), last 40% = held out
(reported only).

**No look-ahead.** Setup detected on bar *i* from bars ≤ *i*; entry at the open of bar *i+1*; a bar that
touches both stop and target counts as the stop; a gap through the stop fills at the open (worse than the
stop); time exit at the close of the last allowed bar.

**Costs.** Kraken Tier-1 taker 80 bps per side + 2 bps slippage per side = 1.64% per round trip (the app's
configured defaults). Results are simulations on past data, not predictions.

## Results (run 2026-11-13)

Held-out equity (risking 0.5% of equity per trade, fees included):

| timeframe | variant | held-out trades | win rate | net / trade | equity | max DD |
|---|---|---|---|---|---|---|
| 15m | no cost gate (previous default) | 109 | 39% | −1.36% | **−21.0%** | 21.3% |
| 15m | 3× cost gate (new default) | 21 | 48% | −0.17% | **−0.7%** | 3.1% |
| 1h | no cost gate (previous default) | 53 | 38% | −1.08% | **−7.0%** | 8.7% |
| 1h | 3× cost gate (new default) | 34 | 44% | −0.50% | **−1.3%** | 3.1% |
| 4h | no gate / 3× gate (gate never binds) | 23 | 43% | +0.12% | −0.6% | 2.6% |

Design period (where the rule was chosen): 15m −32.6% → −10.3%, 1h −13.8% → −11.1% with the gate; 4h unchanged.

## What we concluded

1. **No variant is profitable after Kraken Tier-1 taker fees.** Held-out *gross* edge per trade is positive
   (1h: +0.56% without the gate, +1.14% with it), but a 1.64% round trip consumes it. Trading mode will
   mostly answer "skip" with these fees. That is the correct output, not a malfunction.
2. **Adopted: the 3× cost gate** (`min_reward_cost_ratio: 3.0`, editable per book). It improved equity in
   the design period and held up out of sample at 15m and 1h, cutting drawdowns by roughly 3-7×. It also
   ends ~60-80% of candidates in code before any Grok call (1h held out: 88 candidates gated), which
   directly reduces AI spend.
3. 4h has too few trades (23 held out) to conclude anything.
4. Any change to a trading book can be tested the same way from the GUI ("Test a change (replay)"), which
   records an immutable strategy version with this comparison; promotion needs the candidate to beat the
   current configuration on held-out data after costs with ≥ 20 trades, and your approval. Rollback restores
   the previous configuration version.

## Decision for you

The simulator models **taker market orders** only (policy in `config/kraken_fee_schedule.yaml`: "Do not
lower fees to create more trades"). Kraken's verified Tier-1 *maker* fee is 0.40% vs 0.80% taker, so a
limit-order (maker) entry model would halve the entry cost and could change these conclusions. That needs a credible simulated fill model
for resting orders (queue position, partial fills) and would still be paper-only; it is not built. Say if you
want it.

## Paper short selling (run 2026-11-21)

The same replay, now also trading the mirrored short setups (a bounce in a downtrend, a stretch to the upper band,
a break below the range on volume). Each short pays the 80 bps taker fee and 2 bps slippage per side, a 2 bps
open fee, and borrowing at 4400 bps a year for the hours it is held. The short trades are also judged on their own.

| Variant | Held-out trades (shorts) | Held-out equity, all | Shorts only: mean net per trade | Shorts only: equity |
|---|---|---|---|---|
| cost gate 3x (current default), long only | 34 (0) | -1.30% | n/a | n/a |
| cost gate 3x + shorts | 44 (14) | -4.38% | -1.01% | -1.99% |
| no cost gate + shorts | 85 (39) | -15.53% | -1.76% | -8.88% |
| 3 ATR / 2R + cost gate 3x + shorts | 42 (16) | -7.09% | -3.20% | -2.95% |

The short trades make a little before costs (+1.1% mean gross with the 3x gate) but lose after fees and borrowing,
and adding them makes every variant worse on the held-out period. The samples are small (14 to 39 short trades in
one quarter), so this is not proof that shorts can never work, only that this evidence does not support them.

**Decision:** crypto ships with paper shorts switched off (no `short:` block in `config/market_limits.yaml`).
US stocks have no replay data in this repository and also stay off. India does not allow overnight shorts in cash
equities and is never enabled. Turning a market on is one `short:` block in `config/market_limits.yaml` plus a
restart; every book then shorts automatically unless its own setting is Off.

Reproduce: `.venv/Scripts/python scripts/replay_eval.py --interval 60`.

## Volatility estimator: fixed window vs exponentially weighted (run 2026-11-24)

The idea came from Goldman Sachs' open-source gs-quant (`exponential_volatility`). It was evaluated, not copied,
and gs-quant is not a dependency. The question was whether `trend_following` should size by an exponentially
weighted volatility (EWMA, which reacts faster to a change in volatility) instead of its fixed window.

**Method.** The Lab's own walk-forward on the live server's daily candles (730 days for crypto, about 280 for
US stocks), with the same grid, the same costs from the fee schedule, and the EWMA span equal to the window length,
so only the weighting changes. The evidence is the untouched last 20% (the hold-out) and the stitched
out-of-sample folds after costs, for 81 single symbols and the Lab's two scheduled baskets.

**Rule, fixed before the run:** adopt only if EWMA wins the hold-out in at least 60% of symbols, a one-sided sign
test gives p < 0.05, and it does not lose on both Lab baskets.

| Evidence | EWMA better | Mean Sharpe change | Sign test |
|---|---|---|---|
| Hold-out, single symbols (15 ties left out) | 40 of 66 | +0.03 (median +0.10) | p = 0.054 |
| Walk-forward out of sample, single symbols | 47 of 81 | +0.13 | p = 0.091 |
| Lab basket, crypto top 8 (hold-out Sharpe) | -0.09 → +0.57 | | |
| Lab basket, US top 8 (hold-out Sharpe) | -1.74 → -1.74 (identical) | | |

**Decision: rejected.** The run leaned towards EWMA but missed the significance bar. The real evidence is weaker
than the p-value suggests:

* The crypto symbols share one hold-out period and move together, so they are not independent trials.
* In the Lab's baskets each symbol is capped at 1/8 of the money. That cap binds almost always, so the two estimators
  give the same weights on 99.9% of bars. The crypto basket's difference comes from which settings the re-tuning
  happened to pick, not from the estimator.
* Many US singles tie exactly because the position is at its cap either way.

`trend_following`, the Lab tools and the legacy engine keep the fixed window. The market analyst's regime
volatility was not part of this test and is unchanged. Do not re-run with other spans or decays to rescue the
result. A fair re-test would judge only days after 2026-11-24.

Reproduce: `.venv/Scripts/python scripts/vol_estimator_eval.py` (reads the database), or with
`--json <dump>` for a saved `{symbol: [[ts, o, h, l, c, v], ...]}` file.
