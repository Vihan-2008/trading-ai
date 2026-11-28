# Kronos evaluation

Generated 2026-11-13 13:28:14Z by `scripts/kronos_eval.py --model small` in 1072 s on NVIDIA GeForce RTX 4070 Laptop GPU (fp32 (TF32 disabled), torch 2.11.0+cu128).

Model `NeoQuasar/Kronos-small@901c26c1332695a2a8f243eb2f37243a37bea320`, tokenizer `NeoQuasar/Kronos-Tokenizer-base@0e0117387f39004a9016484a186a908917e22426`, code `67b630e67f6a18c9e9be918d9b4337c960db1e9a`.
All numbers below come from that run (`data/kronos_eval/results.json`). Paper research only.

## Method

- Walk-forward, chronological, zero-shot: at origin i the model sees only the last C closed bars ending at i; the target is close[i+h]. Nothing is fitted on this data.
- 8 independent sampled paths per origin (T=1.0, top_p=0.9). Point forecast = mean sampled close at h; band = 10th-90th percentile of the samples (not a confidence interval).
- Baseline: last close (zero return). Errors are on log returns.
- Skill = 1 - MAE_kronos / MAE_baseline; 95% CI from a paired moving-block bootstrap (blocks cover the overlap of consecutive targets).
- Hit rate: sign agreement, excluding zero moves; also shown excluding |move| < 10 bps. 95% Wilson CI.
- Overlapping targets (stride < h) make origins strongly dependent: the effective sample size is far smaller than n, especially for long horizons.

## Data

| series | source | bars used | first open (UTC) | last open (UTC) | gap bars dropped |
|---|---|---|---|---|---|
| BTC/60 | bulk zip XBTUSD_60.csv | 2160 | 2026-01-01 00:00 | 2026-03-31 23:00 | 0 |
| ETH/60 | bulk zip ETHUSD_60.csv | 2160 | 2026-01-01 00:00 | 2026-03-31 23:00 | 0 |
| SOL/60 | bulk zip SOLUSD_60.csv | 2160 | 2026-01-01 00:00 | 2026-03-31 23:00 | 0 |
| BTC/240 | Kraken public OHLC interval=240 fetched 2026-11-13 12:58Z | 720 | 2026-07-16 12:00 | 2026-11-13 08:00 | 0 |
| ETH/240 | Kraken public OHLC interval=240 fetched 2026-11-13 13:00Z | 720 | 2026-07-16 12:00 | 2026-11-13 08:00 | 0 |
| SOL/240 | Kraken public OHLC interval=240 fetched 2026-11-13 13:02Z | 720 | 2026-07-16 12:00 | 2026-11-13 08:00 | 0 |
| BTC/1440 | Kraken public OHLC interval=1440 fetched 2026-11-13 13:03Z | 720 | 2024-11-23 00:00 | 2026-11-12 00:00 | 0 |
| ETH/1440 | Kraken public OHLC interval=1440 fetched 2026-11-13 13:06Z | 720 | 2024-11-23 00:00 | 2026-11-12 00:00 | 0 |
| SOL/1440 | Kraken public OHLC interval=1440 fetched 2026-11-13 13:10Z | 720 | 2024-11-23 00:00 | 2026-11-12 00:00 | 0 |

## Forecast accuracy

| asset | interval | h | mode | n | stride | MAE Kronos | MAE baseline | skill | skill 95% CI | hit rate (CI) | hit excl. small (n) | p10-p90 coverage |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| BTC | 60m | 4 | trading | 275 | 6 | 0.01083 | 0.00889 | -0.219 | [-0.331, -0.112] | 0.505 [0.45, 0.56] | 0.512 (252) | 0.40 |
| BTC | 60m | 12 | trading | 275 | 6 | 0.02075 | 0.01544 | -0.344 | [-0.523, -0.177] | 0.491 [0.43, 0.55] | 0.490 (261) | 0.29 |
| BTC | 60m | 24 | trading | 275 | 6 | 0.03121 | 0.02249 | -0.388 | [-0.589, -0.180] | 0.527 [0.47, 0.59] | 0.519 (264) | 0.27 |
| ETH | 60m | 4 | trading | 275 | 6 | 0.01504 | 0.01143 | -0.316 | [-0.443, -0.200] | 0.487 [0.43, 0.55] | 0.490 (247) | 0.38 |
| ETH | 60m | 12 | trading | 275 | 6 | 0.02819 | 0.02055 | -0.372 | [-0.571, -0.204] | 0.524 [0.46, 0.58] | 0.521 (259) | 0.23 |
| ETH | 60m | 24 | trading | 275 | 6 | 0.04058 | 0.03085 | -0.315 | [-0.539, -0.093] | 0.538 [0.48, 0.60] | 0.537 (268) | 0.28 |
| SOL | 60m | 4 | trading | 275 | 6 | 0.01565 | 0.01183 | -0.323 | [-0.458, -0.201] | 0.498 [0.44, 0.56] | 0.502 (255) | 0.35 |
| SOL | 60m | 12 | trading | 275 | 6 | 0.02995 | 0.02246 | -0.333 | [-0.511, -0.173] | 0.507 [0.45, 0.57] | 0.509 (267) | 0.25 |
| SOL | 60m | 24 | trading | 275 | 6 | 0.04534 | 0.03310 | -0.370 | [-0.581, -0.140] | 0.500 [0.44, 0.56] | 0.504 (268) | 0.24 |
| BTC | 240m | 6 | trading | 209 | 1 | 0.01464 | 0.01334 | -0.097 | [-0.263, +0.035] | 0.569 [0.50, 0.63] | 0.581 (191) | 0.53 |
| ETH | 240m | 6 | trading | 209 | 1 | 0.02242 | 0.01907 | -0.176 | [-0.418, -0.005] | 0.531 [0.46, 0.60] | 0.535 (200) | 0.46 |
| SOL | 240m | 6 | trading | 209 | 1 | 0.02268 | 0.01934 | -0.173 | [-0.342, +0.008] | 0.555 [0.49, 0.62] | 0.563 (199) | 0.50 |
| BTC | 1440m | 5 | investing | 223 | 2 | 0.05147 | 0.03603 | -0.429 | [-0.686, -0.222] | 0.587 [0.52, 0.65] | 0.592 (218) | 0.35 |
| BTC | 1440m | 20 | investing | 223 | 2 | 0.13020 | 0.07834 | -0.662 | [-1.229, -0.306] | 0.516 [0.45, 0.58] | 0.520 (221) | 0.14 |
| ETH | 1440m | 5 | investing | 223 | 2 | 0.09366 | 0.05251 | -0.784 | [-1.241, -0.329] | 0.565 [0.50, 0.63] | 0.563 (222) | 0.43 |
| ETH | 1440m | 20 | investing | 223 | 2 | 0.19953 | 0.10701 | -0.865 | [-1.537, -0.206] | 0.601 [0.54, 0.66] | 0.605 (220) | 0.29 |
| SOL | 1440m | 5 | investing | 223 | 2 | 0.09677 | 0.05683 | -0.703 | [-1.032, -0.439] | 0.489 [0.42, 0.55] | 0.493 (219) | 0.32 |
| SOL | 1440m | 20 | investing | 223 | 2 | 0.23421 | 0.12843 | -0.824 | [-1.415, -0.439] | 0.529 [0.46, 0.59] | 0.530 (219) | 0.18 |

## Paper strategy after costs (1h)

1h candles; chart() on the last 488 closed bars at each origin; long at next bar open; stop entry-2*ATR14; target entry+2*(entry-stop); max hold 48 bars; stop assumed first if both touched in a bar; one position per asset; costs 80 bps fee + 2 bps slippage per side; filter: median of 8 Kronos 12h close samples / last close - 1 > 0.0164 (round-trip cost)

| asset | variant | setups | trades | win rate | mean net/trade | total net | compounded | max drawdown | note |
|---|---|---|---|---|---|---|---|---|---|
| BTC | all_setups | 398 | 64 | 0.250 | -0.0196 | -1.2542 | -0.7226 | 0.7276 |  |
| BTC | kronos_filtered | 77 | 32 | 0.344 | -0.0185 | -0.5909 | -0.4544 | 0.4706 |  |
| ETH | all_setups | 367 | 62 | 0.323 | -0.0144 | -0.8954 | -0.6075 | 0.6245 |  |
| ETH | kronos_filtered | 60 | 27 | 0.444 | -0.0078 | -0.2107 | -0.2064 | 0.3100 | fewer than 30 trades: too few to conclude |
| SOL | all_setups | 400 | 66 | 0.242 | -0.0229 | -1.5123 | -0.7897 | 0.7936 |  |
| SOL | kronos_filtered | 75 | 26 | 0.269 | -0.0232 | -0.6026 | -0.4653 | 0.4832 | fewer than 30 trades: too few to conclude |
| pooled | all_setups |  | 192 | 0.271 | -0.0191 | -3.6619 | -0.9771 | 0.9782 |  |
| pooled | kronos_filtered |  | 85 | 0.353 | -0.0165 | -1.4042 | -0.7685 | 0.7865 |  |

## Policy (`data/kronos_eval/policy.json`)

| interval | h | mode | use_in_decisions | reason |
|---|---|---|---|---|
| 60m | 4 | trading | false | observational: skill CI lower bound > 0 for only 0/3 assets |
| 60m | 12 | trading | false | observational: skill CI lower bound > 0 for only 0/3 assets |
| 60m | 24 | trading | false | observational: skill CI lower bound > 0 for only 0/3 assets |
| 240m | 6 | trading | false | observational: skill CI lower bound > 0 for only 0/3 assets |
| 1440m | 5 | investing | false | investing horizon: observational only (0/3 assets with skill CI lower bound > 0) |
| 1440m | 20 | investing | false | investing horizon: observational only (0/3 assets with skill CI lower bound > 0) |

## Findings

These findings were written by hand after reading the run above. The diagnostics quoted in them
were computed from the cached sample paths in `data/kronos_eval/cache/`.

**Kronos-small showed no forecasting skill on this data. Every (asset, interval, horizon) is
observational only.**

1. **Accuracy is worse than "no change" everywhere.** Skill is negative in all 18 cells:
   - 1h: −0.22 to −0.39. Every 95% CI is entirely below 0.
   - 4h: −0.10 to −0.18. BTC and SOL CIs touch 0; the ETH CI is below 0.
   - Daily: −0.43 to −0.87.

   No cell has a CI lower bound above 0.
2. **This is not an alignment bug.** At step 1, the mean of the 8 sampled closes already moves
   0.29–0.46% on average away from the last close (mean |log move|). Realized 1h moves average
   0.44–0.61%. The correlation of this move with the realized move is between −0.09 and +0.16.
   Measuring Kronos's moves from its own step-1 value instead of the last close (steps 2–12) still
   loses to the baseline. The forecast therefore adds noise of about the size of the real moves,
   with no usable signal.
3. **The paths lean upward.** In Q1 2026, mean predicted 4h and 12h log returns were positive
   (+0.11% to +0.55%) while realized returns were negative. Some of the error is this bias.
4. **The bands are far too narrow.** The 10th–90th percentile band of 8 samples covers the realized
   close only 23–40% of the time at 1h, 46–53% at 4h and 14–43% at daily. A calibrated band would
   cover about 80%. The band shows the model's sampling spread, not real uncertainty. It must not
   be read as a range the price is likely to stay in.
5. **Hit rates are coin flips.** At 1h, hit rates are 0.49–0.54, and every CI includes 0.5.
   Some 4h and daily cells (0.53–0.60) are above 0.5 on paper. With heavily overlapping targets
   their effective sample size is far below n, so they are not evidence of direction skill.
6. **Paper strategy: the setups lose money after costs with or without Kronos.**
   - All setups (pooled): 192 trades, 27% winners, mean −1.91% net per trade (SE 0.21%).
     Costs are 1.64% per round trip, roughly the mean loss.
   - The Kronos filter (median 12h forecast > 1.64%) keeps 85 trades, 35% winners, mean −1.65%
     (SE 0.36%). The mean difference of +0.26 percentage points is well inside one combined
     standard error.
   - The filtered book loses less in total only because it trades less. Per asset it has 26–32
     trades, too few to conclude anything.
   - The filter does not make the strategy profitable, and the improvement is not statistically
     distinguishable from zero.
7. **Caveats.**
   - The 1h test covers one quarter (Q1 2026), mostly a falling market. The 4h test covers four
     months (Jul–Nov 2026). Daily origins start after 256 days of context (about Aug 2025).
     Kronos's pretraining corpus is not published, so overlap with the early daily context cannot
     be ruled out. That overlap would favour Kronos, and it still lost.
   - Only Kronos-small was evaluated. Kronos-mini (the only checkpoint that could plausibly run on
     a small host) was not evaluated and has no policy.
   - 8 samples per origin; T = 1.0 and top_p = 0.9 were not tuned. Tuning them on this data would
     be in-sample.
   - GPU time: the first run (1h, 4h, and daily BTC/ETH) was interrupted by a network reset while
     fetching SOL daily candles. The rerun reused the cached forecasts and computed SOL daily plus
     the strategy forecasts. The "1072 s" in the header covers only the rerun; total inference time
     was about 50 minutes.

Recommendation: keep `use_in_decisions` false everywhere (as the policy says). If the forecast is
shown at all, show it only as an illustration, labelled with the band coverage above.
