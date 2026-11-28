# Kronos forecasting

Kronos (https://github.com/shiyu-coder/Kronos, MIT license) is a decoder-only foundation model for
OHLCV candles. This app uses it **only to draw a forecast band on the chart and, where the offline
evaluation allows it, as one input to paper-trading decisions**. Every trade in this app is
simulated. The evaluation results and the resulting policy are in [KRONOS_EVAL.md](KRONOS_EVAL.md).

## Pinned versions

| item | value |
|---|---|
| Kronos code | `vendor/kronos` at `67b630e67f6a18c9e9be918d9b4337c960db1e9a` (master, 2026-04-13, "Merge pull request #243") |
| Kronos-mini | `NeoQuasar/Kronos-mini@f4e68697d9d5aed55cef5c96aabc3376bcad9f81` (4.1M params, 16.4 MB safetensors) |
| Kronos-small | `NeoQuasar/Kronos-small@901c26c1332695a2a8f243eb2f37243a37bea320` (24.7M params, 99.0 MB) |
| Kronos-base | `NeoQuasar/Kronos-base@2b554741eca47781b64468546e77fef3e85130e6` (102.3M params, 409 MB; not used) |
| Tokenizer-2k | `NeoQuasar/Kronos-Tokenizer-2k@26966d0035065a0cae0ebad7af8ece35bc1fb51c` |
| Tokenizer-base | `NeoQuasar/Kronos-Tokenizer-base@0e0117387f39004a9016484a186a908917e22426` |
| Python packages | `requirements-kronos.lock` (torch 2.11.0, pandas 2.2.2, numpy 2.5.4, einops 0.8.1, huggingface_hub 0.33.1, safetensors 0.6.2, tqdm 4.67.1) |

All five Hugging Face repos contain `model.safetensors` + `config.json` only (no pickle files).
The SHAs were resolved with `huggingface_hub.model_info(repo).sha` on 2026-11-13 and the runner
always loads with `revision=<sha>`. `KronosRunner.available()` refuses to run unless all three
revisions are full 40-character SHAs and the checkout's `.git/HEAD` matches the code revision.

### Model / tokenizer pairing and context

| model | tokenizer | max context (tokens = candles) |
|---|---|---|
| Kronos-mini | Kronos-Tokenizer-2k | 2048 |
| Kronos-small | Kronos-Tokenizer-base | 512 |
| Kronos-base | Kronos-Tokenizer-base | 512 |

Verified against the checkout (`model/kronos.py`):

- `KronosPredictor(model, tokenizer, device=None, max_context=512, clip=5)`; device auto-detects
  cuda > mps > cpu.
- `predict(df, x_timestamp, y_timestamp, pred_len, T=1.0, top_k=0, top_p=0.9, sample_count=1, verbose=True)`.
  `x_timestamp` / `y_timestamp` must be pandas **Series** of datetimes (the code uses `.dt`).
- `sample_count > 1` **averages** the sampled paths inside `auto_regressive_inference`
  (`np.mean(preds, axis=1)`). To get a spread, `KronosRunner` submits N copies of the series with
  `sample_count=1` through `predict_batch` (each copy is an independent sample) and computes the
  band itself.
- Inputs are z-normalised per series over the context and clipped at ±5 σ.
- Self-attention in both the model and the tokenizer decoder is causal. With context + horizon ≤
  the max context, the first k steps of a longer sampled path have exactly the same distribution as
  a k-step forecast. Checked bit-identical: same seed, 24-step vs 4-step paths, max |diff| = 0.0.
  When context + horizon exceeds the window, the code slides the window and this no longer holds.
  For that reason the evaluation uses context = 512 − max horizon (488 bars for 1h, 506 for 4h).
- `amount` (quote turnover) is passed explicitly as `close * volume`. Kronos's own default would be
  `volume * mean(OHLC)`.

## Setup as actually run (Windows 11, Python 3.12.x, Git Bash)

```bash
# 1. code, pinned
mkdir -p vendor
git clone https://github.com/shiyu-coder/Kronos.git vendor/kronos
git -C vendor/kronos checkout 67b630e67f6a18c9e9be918d9b4337c960db1e9a

# 2. separate venv (torch is never installed into .venv)
py -3.12 -m venv .venv-kronos
.venv-kronos/Scripts/python -m pip install --upgrade pip
.venv-kronos/Scripts/python -m pip install torch --index-url https://download.pytorch.org/whl/cu128
.venv-kronos/Scripts/python -m pip install einops==0.8.1 huggingface_hub==0.33.1 pandas==2.2.2 \
    tqdm==4.67.1 safetensors==0.6.2 numpy psutil
.venv-kronos/Scripts/python -m pip freeze   # -> requirements-kronos.lock
# reproduce later with:
#   .venv-kronos/Scripts/python -m pip install -r requirements-kronos.lock
```

`matplotlib` from the upstream `requirements.txt` is only used by the upstream examples and was not
installed. `psutil` is only used for the memory measurement. The trading app's own `src/` is put on
`sys.path` by the scripts. The Kronos venv does not need the app's dependencies for evaluation.

Weights download into the Hugging Face cache (`~/.cache/huggingface/hub`) on first load. On Windows,
huggingface_hub warns that symlinks are unsupported without Developer Mode, and that `hf_xet` is not
installed. Both warnings are harmless: it falls back to file copies and plain HTTP. On a server,
download once and then set `HF_HUB_OFFLINE=1`, so the forecast service never reaches the network.

Hardware used:

- Laptop: AMD Ryzen 9 7940HS (8 cores / 16 threads), NVIDIA GeForce RTX 4070 Laptop GPU (8 GB, driver 621.14).
- Evaluation: `torch 2.11.0+cu128`, fp32 (TF32 off).

## CPU memory and latency (measured)

Measured in a separate venv with the CPU-only wheel (`torch==2.11.0+cpu`, from
`https://download.pytorch.org/whl/cpu`), because the CUDA build maps extra libraries. Setup: one
fresh process per run, a real XBTUSD 1h context of 512 bars, `pred_len=24`, 8 independent samples
(batch of 8), `device="cpu"`, 3 forecasts per run. Peak RSS is the Windows peak working set from
`psutil` (`peak_wset`).

| model | torch threads | RSS after `import torch`+numpy | RSS after model load | **peak RSS** | load time | latency per forecast (8×24) |
|---|---|---|---|---|---|---|
| Kronos-mini | 1 | 196 MB | 279 MB | **402 MB** | 0.8–7.0 s¹ | 12.3–13.1 s |
| Kronos-mini | 4 | 195 MB | 275 MB | **418 MB** | 0.8 s | 6.6–7.1 s |
| Kronos-small | 1 | 195 MB | 353 MB | **528 MB** | 1.0 s | 67.2–68.5 s |
| Kronos-small | 4 | 196 MB | 354 MB | **531 MB** | 1.0 s | 36.7–36.8 s |

¹ The first run included the one-time download of the weights.

These are Windows numbers on a fast desktop-class CPU. On the Oracle host, expect Linux RSS of the
same order. Latency will be several times higher on a small shared vCPU.

GPU (RTX 4070 Laptop, fp32, Kronos-small, context 488, 24 steps): about 6 sampled sequences per
second, roughly flat from batch 16 to 64. Batch 128 slows to about 1.5/s. Batches of 256 and more
overflow the 8 GB card into shared memory and practically stall. Kronos recomputes the full window
every step (no KV cache), so cost grows with context × steps.

### Recommendation for the production host

**Neither checkpoint fits the current production container.** The host is a ~1 GB VM with
`mem_limit: 700m` shared by 5 Python processes. Kronos-mini alone peaks at about 400 MB, more than
half the container limit. Most of that (about 195 MB) is torch itself, so a smaller checkpoint
cannot fix it. Kronos-small peaks at about 530 MB. Adding either one to the existing 5 processes
would risk OOM-killing the trading services.

If forecasts are wanted in production:

1. Preferred: run the forecast service as its own container, with its own memory limit (≥ 600 MB
   for mini), on a host that has the RAM. One example is an Oracle Ampere A1 instance. It needs
   the same database, the CPU-only torch wheel, and `HF_HUB_OFFLINE=1` after the first download.
   Kronos-mini is the checkpoint to use there: about 400 MB peak, and 7–13 s per 8-sample forecast
   on one to four fast cores. Kronos-small costs about 5× the CPU time for the same request.
2. Alternatively, run the forecast service on the development machine against the production
   database. Forecast rows carry their own provenance, so this is safe as far as the data goes.

Kronos-small, the checkpoint that was evaluated, showed no skill. It was worse than "price stays
the same" for every asset, interval and horizon tested, and its bands were badly under-dispersed
(see KRONOS_EVAL.md). Kronos-mini has not been evaluated. Given that, the practical recommendation
is **not to deploy Kronos on the production host at all for now**. Spending scarce memory on a
forecast that is observational everywhere is not justified.

Whichever checkpoint is deployed, its decision use is governed by the evaluation policy, and that
policy applies only to the exact model and revision it was evaluated for. Pass `model_id` and
`model_revision` to `forecast_allowed` to enforce this. The evaluation in KRONOS_EVAL.md was run
on the checkpoint named in its header. Deploying a different checkpoint requires re-running
`scripts/kronos_eval.py --model <name>` and using the policy that run produces.

## Code

| file | role |
|---|---|
| `src/trading_ai/forecast/candles.py` | `validate_closed(...) -> Validated \| str`: rejects non-finite or non-positive prices, high < max(open, close), low > min(open, close), negative volume, unsorted or conflicting-duplicate timestamps. De-duplicates exact duplicates, drops a still-open last candle, and keeps only the last contiguous segment. `cutoff_ts` = close time of the last observed candle. |
| `src/trading_ai/forecast/kronos_runner.py` | `KronosRunner`: lazy torch / pandas / vendored imports (`KRONOS_REPO_PATH`, default `vendor/kronos`). `available()` never raises. `predict()` returns `path=[[ts_close, mean, p10, p90], …]` for the close, plus `last_close`, `range_method` and `params` (seeded with `torch.manual_seed`). |
| `src/trading_ai/forecast/service.py` | `ForecastService(cfg, sf, runner, targets)` with `targets=[(symbol, interval_min, horizon_steps, context_bars)]`. One row per (symbol, interval, cutoff, horizon, model, revision). Inference runs in `asyncio.to_thread`. A failure writes a `status="failed"` row with a redacted, truncated error, never a fallback forecast. If the runner is unavailable it writes no rows and sends an `unavailable` heartbeat. |
| `src/trading_ai/forecast/policy.py` | `load_policy`, `forecast_allowed(policy, interval, horizon, mode, model_id=None, model_revision=None)`. Investing mode always returns False. Trading mode returns True only for entries marked `use_in_decisions: true`. Default is deny. |
| `src/trading_ai/forecast/evaluation.py` | Pure-numpy metrics, bootstrap and paper-trade simulator used by the evaluation. |
| `scripts/kronos_eval.py` | The walk-forward evaluation. Writes `data/kronos_eval/results.json`, `data/kronos_eval/policy.json` and `docs/KRONOS_EVAL.md`. |

## Enabling the forecast service

The forecast service must run inside the Kronos environment (torch). In the main `.venv`,
`available()` returns `(False, "missing Python packages: torch, …")`, and the service only reports
`unavailable` in its heartbeat.

```python
from trading_ai.forecast.kronos_runner import KronosRunner
from trading_ai.forecast.service import ForecastService

runner = KronosRunner(
    "NeoQuasar/Kronos-mini", "f4e68697d9d5aed55cef5c96aabc3376bcad9f81",
    "NeoQuasar/Kronos-Tokenizer-2k", "26966d0035065a0cae0ebad7af8ece35bc1fb51c",
    "67b630e67f6a18c9e9be918d9b4337c960db1e9a", max_context=2048, device="cpu",
)
# context_bars = 512 - horizon keeps the evaluated setting for Kronos-small; mini allows more
svc = ForecastService(cfg, sf, runner, [("BTC/USD", 60, 24, 488), ("ETH/USD", 60, 24, 488)])
await svc.run_forever(poll_seconds=60)
```

Notes:

- One 24-step forecast also covers h = 4 and 12 for display, because of the causal-prefix
  property above. The desk reads the forecast row for the exact latest cutoff, and stale forecasts
  are never used.
- The service needs `context_bars` closed, contiguous candles (`min_bars` defaults to
  `context_bars`). Marketdata must therefore store at least that many bars of the interval.
- To install it in a container: pip install the CPU torch wheel plus the lock file's other pins,
  copy `vendor/kronos` (or set `KRONOS_REPO_PATH`), pre-download the two HF repos at the pinned
  revisions, then set `HF_HUB_OFFLINE=1`.
- The decision policy file is produced by `scripts/kronos_eval.py` at `data/kronos_eval/policy.json`.
  The app setting `FORECAST_POLICY_PATH` (default `config/forecast_policy.json`) must point to it,
  or receive a copy of it. A missing file means every forecast is observational.
