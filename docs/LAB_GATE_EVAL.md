# Strategy Lab: how often noise is called "robust", and the gate before lab findings trade

The owner wants Strategy Lab findings to drive paper trading automatically. Before that is safe, the Lab's
"robust" label has to be rare on data with no edge. `scripts/lab_gate_eval.py` runs every Lab tool on pure
random walks (ma_crossover, trend_following, mean_reversion on 2 symbols x 700 daily bars; pairs and stat_arb
on 6 symbols x 900 bars; 4 walk-forward folds) and counts the labels.

## Before (run 2026-11-21, 200 noise seeds)

"Robust" needed deflated Sharpe >= 0.9 and PBO <= 0.3, or PBO > 0.3 when the in-sample pick lost money on
unseen data in at most 10% of the CSCV splits (the "all settings worked about equally well" excuse).

| Tool | Robust on noise | ...only because of the excuse |
|---|---|---|
| ma_crossover | 2 / 200 | 2 |
| trend_following | 6 / 200 | 5 |
| mean_reversion | 5 / 200 | 0 |
| pairs | 7 / 200 | 1 |
| stat_arb | 2 / 200 | 0 |
| **all** | **22 / 1000** | **8** |

## Change

On a drifting price every long-biased setting makes money, so "the pick rarely lost" is what market drift
looks like, not an edge. The excuse now applies only to the market-neutral tools (pairs, stat_arb), where it
was introduced for a planted, genuinely cointegrated pair whose settings all work equally well. The
single-asset tools still report the number but no longer use it. A robust verdict now says how it passed
(`robust_via`: `strict` or `equal_settings`). The seven noise seeds that had passed this way for
ma_crossover and trend_following are pinned in `tests/test_lab.py`.

## After

Same 200 seeds, run 2026-11-21 after the change (401 s):

| Tool | Robust on noise | ...only because of the excuse |
|---|---|---|
| ma_crossover | 0 / 200 | - |
| trend_following | 1 / 200 | - |
| mean_reversion | 5 / 200 | - |
| pairs | 7 / 200 | 1 |
| stat_arb | 2 / 200 | 0 |
| **all** | **15 / 1000** | **1** |

Both targets are met: ma_crossover plus trend_following give 1 in 400 (at most 1 allowed), and all tools
give 15 in 1000 (at most 15 allowed), down from 22. Pairs and stat_arb are unchanged, as expected: they keep
the excuse, and their one pass through it (pairs seed 133: PBO 33%, the pick lost on unseen data in 4% of
splits) is the same seed as before. The other 14 pass the strict rule. About 1.5% per run is still too many
for a label to change trading on its own, so the gate below is required.

## The label is not a gate

At about 1.5% per run, 15 runs per cycle (5 tools x 3 markets) give roughly a 20% chance of at least one
false "robust" per cycle. So a robust label alone must not change trading. The planned gate (not built yet):

1. **Ledger** of every Lab run. A family is tool x market x symbol set; scheduled runs at most weekly per
   family. Manual runs never count.
2. **Candidate**: robust, hold-out Sharpe > 0, and a Bonferroni bar over the families tried in the last year
   (at least 15). The settings and the last bar the Lab saw are frozen.
3. **Forward confirmation** on bars the Lab never saw: checked at 60, 90 and 120 new daily bars; needs at
   least 6 trades, a t-statistic >= 1.28 and (directional tools) a return above holding. Expired candidates
   lock their family out for 90 bars.
4. **Phase B (needs the owner's go-ahead on the default)**: a confirmed finding trades in a capped "lab
   sleeve" of its market's trading book, at most 10% of the book in total, starting at a quarter size and
   stepping up only while it keeps working. Demoted automatically on a live t-statistic <= -1, a drawdown
   over twice the walk-forward maximum, or two bad re-runs in a row.

Acceptance before Phase B: at most 1 confirmed finding per 1000 noise runs; planted pair and reversal
confirmed in at least 14 of 20 seeds, planted trend in at least 10 of 20.

Reproduce: `.venv/Scripts/python scripts/lab_gate_eval.py 200` (about 10 minutes).

## Gate acceptance (run 2026-11-21, fresh seeds)

`src/trading_ai/lab/gate.py` holds the candidate rule and the forward confirmation as pure functions.
`scripts/lab_gate_accept.py` lets the Lab see the first part of each series, then runs the frozen finding on
the next 120 bars it never saw. Seeds 20000-20199 (noise) and 30000-30019 (planted) were not used to set any
rule. Families tried were counted as 15, the minimum.

| Data | Runs | Robust | Candidate | Confirmed | Target |
|---|---|---|---|---|---|
| noise, all 5 tools | 1000 | 9 | 0 | **0** | at most 1 |
| planted pair (pairs) | 20 | 20 | 17 | **15** | at least 14 |
| planted reversal (stat_arb) | 20 | 20 | 20 | **20** | at least 14 |
| planted trend (ma_crossover) | 20 | 18 | 13 | **12** | at least 10 |
| planted trend (trend_following) | 20 | 17 | 13 | **12** | at least 10 |

Every target is met. The Bonferroni bar alone removed all 9 noise "robust" labels. Real findings confirm
at 60 bars (the reversal) up to 120 bars (slow trends), so a new finding needs about 3 to 6 months of new
daily bars before it could trade. Reproduce: `.venv/Scripts/python scripts/lab_gate_accept.py 200 20`
(about 11 minutes).

## Phase B: confirmed findings trade on paper (added 2026-11-22)

A confirmed finding of a long-only tool (MA crossover, trend following, mean reversion) is promoted to
**active** by the research service while Lab trading is on for its market (`auto`, the default) and fewer
than 4 findings are active there. Stat-arb findings stay confirmed (research only). Pairs findings trade
where `market_limits.yaml` has `lab_short` switched on, which is crypto only (see "Phase C" below).

* **Its own book.** Active findings trade only in `lab:<market>`, a trading book with no settings. The ledger
  (`risk/lab_ledger.py`) funds it from `trading:<market>` (one slot per active finding: min(10% / n, 5%) of the
  two books together) and sweeps the cash back when it is over 110% of that, when nothing is active, or when Lab
  trading is off. At most one top-up and one sweep a day. Nothing else can fund, create or control it.
* **Sizes.** A finding starts on a quarter of its slot, times the gross-exposure cap (50%). It may use half
  after 30 daily marks and all of it after 60, while its live returns are not below zero on average; the ledger
  also caps by time since its first fill. Every entry is resized by the ledger to what the finding has left.
* **Orders.** At each closed daily bar the frozen rule's target weights become `lab_entry` / `lab_exit` requests
  (`research/live.py`). The ledger checks every field: active finding, its own symbols and market, Lab trading
  on, the trading book active, one owning finding per symbol, a 5-bar wait after a stop-out. Each entry gets
  the hard 5% stop.
* **Backstop.** The ledger closes a Lab holding when its finding is no longer active, Lab trading is off, the
  research service has been silent for 3 bars, or nothing owns it. Pausing or closing the trading book does
  the same to the lab book.
* **Demotion.** t <= -1 after 20 live marks, a drawdown over twice the walk-forward's worst, or two scheduled
  re-runs in a row judged over- or underfit. The family is then locked out for 90 bars.
* **Rollback.** `trading-ai rollback-check` refuses while a lab book holds money or positions or has open orders.
  Switch Lab trading off (`POST /api/v2/lab/mode {"market": "crypto", "mode": "off"}`) and let the ledger empty it.

**Small accounts.** A finding's live marks and its ramp-ups start only after its first fill. So a finding
whose orders are all below the market's minimum order never trades and never grows. At $1,000 in a market:
one active finding starts with $6.25, about $0.78 per symbol across 8 symbols. That clears crypto's $0.50
minimum but not the US $1.00 minimum. With 4 active crypto findings it is about $0.39 per symbol, below $0.50.
Such a finding records why it is waiting (`live.waiting` in `/api/v2/lab/findings`). Whether to round small
first orders up to the minimum is an open design decision, not done silently.

**Ledger loss cap.** When a lab book has lost 3% of its market's money (trading + lab) since it started, the
ledger halts it: no more top-ups and no new entries; stops and exits keep running. Resetting the trading book's
halt (`reset_halt`) clears it.

## Phase C: paper pair trades in lab:crypto (added 2026-11-23)

The owner chose paper shorts for crypto only, and only for gate-confirmed pairs findings. The desk's own
directional shorts stay off, because they lost after costs in the held-out replay (`docs/STRATEGY_EVAL.md`).

* **Limits.** `markets.crypto.lab_short` in `config/market_limits.yaml`: shorts up to 30% of the lab book's equity,
  one symbol short up to 25%, borrowing at 4,400 bps a year and a 2 bps opening fee, the same costs the Lab
  tests with. `short:` is still absent everywhere, so `trading:crypto` cannot short.
* **The gate counts pair trades.** A pair trade opens two legs; the forward confirmation now counts it once, so
  "at least 6 trades" means 6 pair trades. Pairs findings that were waiting or confirmed under the old count
  are re-checked on the same frozen forward test (migration step 10).
* **Frozen pairs.** When a pairs finding is confirmed, the pairs its forward test traded (symbols, hedge ratio,
  spread mean and spread) are stored on it. Live trading replays exactly those pairs from the Lab's last bar.
* **Opening.** A flat pair opens only while the replay holds it and the gap is still between the entry level and
  the 4x stop: it never joins a trade that is already part-way back. Money is split by the hedge ratio (not
  always equal money). The ledger opens both legs in one transaction, scaled together to fit every cap and the
  fund brake, or neither; the filled long:short money must be within 5% of the hedge ratio.
* **Closing.** Both legs close at the same bar when the replay lets go of the pair. No per-leg stops: the ledger
  closes the pair when it has lost 5% of the money in it (never on a stale price), and closes a leg whose partner
  is gone. A pair stopped twice is dropped; with every pair dropped the finding is demoted. A pairs finding
  retires 240 bars after the Lab's last bar, because hedge ratios go stale; the Lab may then find fresh pairs.
* **Live marks** include what borrowing the short legs cost, so ramp-ups and demotions judge results after it.
* **Expect few.** At 80 bps a side, four legs per round trip, most pairs do not pass the gate.
* **Rollback.** Images before this change refuse a market file with `lab_short:`. Switch Lab trading off for crypto,
  wait for `trading-ai rollback-check`, then use `deploy/rollback/pre-pairs-market_limits.yaml`.
