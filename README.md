# Trading AI — autonomous crypto **paper** trading

A 24/7 paper-trading system: Grok + six Python agents propose trades, an **independent risk
engine** decides, and a simulator fills orders against Kraken's **public** order book.

> **No real money.** There is no exchange login, no API key for any exchange, and no order
> endpoint anywhere in the code. `TRADING_MODE` can only be `paper`. Tests enforce this.
>
> **No promise of profit.** This app does not guarantee any profit, and you can lose money. Backtests,
> shadow tests and "self-improvement" can and do fail to predict future results. Treat every metric here
> as a description of the past. Nothing here is financial advice.
>
> **Paper first.** Run the app with paper money until you have seen how it behaves over months, then
> decide for yourself whether to try real money. The optional real-money executor (`docs/LIVE_TRADING_DESIGN.md`)
> enforces this: it will not move past its shadow test until the paper book has at least 60 days and
> 30 round trips of history, and it starts with small caps you set on the server.
>
> **A goal is a yardstick, not a promise.** You can set a monthly goal on the dashboard. The app tracks it and
> shows how realistic it is for the money in your books. It never takes more risk to reach it.
>
> **Your changes are kept.** Settings made on the dashboard live in the database, and server-side
> overrides go in `config/app.local.yaml` (git-ignored). An update replaces the shipped files only.

## Use it yourself

This repository holds the app's code and nothing else: no account, key, password, server address, portfolio or
trading history of the person who wrote it. What you set up is yours, and stays on your own computer or server.

**What you need:** Python 3.12 or newer to run it on your computer, or a small Linux server to run it all the time
(see "Run it 24/7 in the cloud"). Every key is optional:

| Setting in `.env` | What it adds | Cost |
|---|---|---|
| `XAI_API_KEY`, or a Grok Bot routine (Settings › Grok Bot) | The AI desk. Without either, the desk runs on its rules. | xAI API: paid per use |
| `TIINGO_API_KEY` | US stocks. Indian stocks and the USD/INR rate need no key. | Free tier |
| `LLM_PROVIDER` and `LLM_API_KEY` | A backup model (Groq or Gemini) | Free tier |
| `SEC_USER_AGENT` | Big institutions' holdings (your own name and email, sent only to sec.gov) | Free |

**Steps:**
1. Get the code: `git clone https://github.com/Vihan-2008/trading-ai.git`, then `cd trading-ai`.
2. Follow "Run locally" below. Copy `.env.example` to `.env` and fill in only what you want. `.env` is
   git-ignored, so your keys never go into a commit.
3. Open http://127.0.0.1:8000. The first screen asks how much paper money to start with.
4. Optional: run it 24/7 on your own server (below). The deploy scripts ask for your dashboard password and keys
   in your own terminal and keep them only on that server.

The real-money executor (`src/trading_ai/live/`) cannot trade real money: a live book can at most record what it
would have done (shadow), there is no broker connection, and `config/live_limits.yaml` ships with everything off.
See `docs/LIVE_TRADING_DESIGN.md` and `docs/LIVE_RUNBOOK.md`.

## How it fits together

```
 Kraken public data ─▶ marketdata ─▶ DB ◀── orchestrator (6 agents, Grok optional)
                                     │            │ order intents only
                                     ▼            ▼
                         supervisor ◀─▶ risk engine (separate process) ─▶ paper fills ─▶ ledger
                                     ▲
                              read-only dashboard (api)
```

| Process | Does |
|---|---|
| `marketdata` | Polls public quotes, order books and candles (allow-listed public endpoints only) |
| `orchestrator` | Runs the agents and the strategy lifecycle; writes **intents**, never trades |
| `risk` | Only path from intent to fill. Hard limits from `config/risk_limits.yaml`, kill switch, ledger |
| `supervisor` | Spawns/restarts all processes, watches heartbeats, pauses trading on stale data or error spikes, sends alerts |
| `api` | Read-only dashboard at http://127.0.0.1:8000 |

### The six agents
1. **Market Analyst** — rules-based regime/volatility; Grok may only *lower* the risk multiplier.
2. **Sentiment** — Grok sentiment; can only *reduce* position size (neutral if Grok is unavailable).
3. **Strategy** — champion strategy × AI multipliers (clamped to ≤ 1) → order intent.
4. **Evaluator** — Sharpe/Sortino/drawdown/win rate from the paper ledger; optional Grok commentary.
5. **Researcher** — Grok (or a deterministic fallback search) proposes parameter sets within fixed bounds; each must pass a walk-forward test to become a *challenger*.
6. **Ops** — explains incidents and suggests an action from an allow-list; recovery itself is deterministic.

### Safety design
- Risk limits: read-only file, frozen in memory, SHA-256 recorded on every decision. Agents never load or write it.
- `agents/`, `llm/`, `orchestrator/` cannot import `trading_ai.risk`; `risk/` cannot import AI code (tested).
- On PostgreSQL the orchestrator uses a restricted DB login with **no write access** to risk decisions, fills, positions, account, snapshots or the kill switch.
- AI output is validated against strict schemas; invalid output is discarded and rules take over.
- Kill switch on max drawdown (manual reset). Daily-loss limit → reduce-only. Exits are never throttled.
- Grok calls have a daily token/request budget, a cache, retries and a circuit breaker.

### Strategy lifecycle and rollback
`proposed → walk-forward test → challenger → ≥48 h shadow test on new data → pending_approval → (you approve) → champion`.
Rollback is automatic if live paper drawdown since promotion exceeds 5%, or the previous champion
clearly beats the new one on the same post-promotion data. Every version is immutable and kept.
A candidate waiting for approval also appears on the dashboard's to-do list with its real test result (a candidate can qualify by losing less than the current strategy). Approve or reject it there (Settings › Advanced › System status) or with the commands below. This older engine trades only the pre-upgrade paper account; the v2 portfolios never use it.

## Run locally (Windows / macOS / Linux)

```bash
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"     # macOS/Linux: .venv/bin/python
cp .env.example .env                                 # add XAI_API_KEY to enable Grok (optional)
.venv/Scripts/trading-ai check-config
.venv/Scripts/trading-ai run                         # starts everything; Ctrl+C to stop
```

Open http://127.0.0.1:8000 for the dashboard.

### Useful commands
| Command | Purpose |
|---|---|
| `trading-ai status` | Cash, positions, flags, service health, active strategies |
| `trading-ai strategy list` | All strategy versions |
| `trading-ai strategy approve <id>` | Promote a `pending_approval` challenger (human only) |
| `trading-ai strategy reject <id>` / `rollback` | Reject a candidate / reinstate previous champion |
| `trading-ai kill-switch status` / `reset` | Inspect or reset the kill switch after review |
| `trading-ai kill-switch resume-trading` | Clear a supervisor pause manually |
| `trading-ai backtest --strategy trend_following --param fast_ema=10` | Backtest on stored candles |
| `trading-ai service <name>` | Run one service in the foreground (debugging) |
| `trading-ai jarvis-token new` / `revoke` / `status` | The read-only token for the JARVIS desktop app's status feed (human only) |

### Connect it to JARVIS (optional)
The [JARVIS desktop app](https://github.com/Vihan-2008/jarvis) can show this app's paper figures in a read-only panel.
On the computer or server that runs this app, run `trading-ai jarvis-token new`. The token is shown once, and only its
hash is kept. Then, in JARVIS, type `/trading` and paste the token together with this dashboard's `https://` address.
The token reads `GET /api/jarvis/v1/status` and nothing else. It never unlocks the dashboard or any route that changes
something. `trading-ai jarvis-token revoke` turns it off. With no token made, the feed refuses every call.

### Tests
```bash
.venv/Scripts/python -m pytest -q
.venv/Scripts/python -m ruff check src tests
.venv/Scripts/python -m mypy src
```

## Run it 24/7 in the cloud (laptop can be off)

You need a small Linux server with **Ubuntu 24.04, 2 GB+ RAM and SSH-key login**:

- **Free:** Oracle Cloud "Always Free" Ampere A1 VM (up to 4 CPUs / 24 GB). Log in as `ubuntu`,
  so add `-User ubuntu` to the deploy command. In the Oracle console, open TCP ports 80 and 443
  in the subnet's security list (the deploy script opens them on the server itself).
- **Paid:** DigitalOcean, Hetzner, Vultr, Linode... about $5–12/month, root login.

Running fully free: choose **Groq** (free key, no card) or **Gemini** (free key) when
`set-secrets.ps1` asks for an AI model, or skip it to run on rules only. The schedule keeps
AI usage to roughly 80 calls a day, well under the free limits. Check the key and model with
`.\deploy
`.\deploy\remote.ps1 llm-test`.

The deploy scripts are Windows PowerShell scripts, run from your own computer.

1. Make an SSH key for this app once, then add its public half to the server when you create it:
   ```powershell
   ssh-keygen -t ed25519 -f "$env:USERPROFILE\.ssh\trading_ai_ed25519"
   Get-Content $env:USERPROFILE\.ssh\trading_ai_ed25519.pub
   ```
2. Deploy from this folder (first run installs Docker, a firewall, swap, backups):
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1 -Server <server-ip> -User ubuntu
   ```
   (use `-User root`, or leave it out, for providers that log in as root)
   It asks you for a **dashboard password** and, optionally, your **Grok API key** and a
   Discord webhook. These are typed into your own terminal and stored only on the server.
3. Open the dashboard on any device: `https://<server-ip-with-dashes>.sslip.io`
   (e.g. `https://203-0-113-10.sslip.io`), user `admin` + your password.

After that:

| Task | Command |
|---|---|
| Deploy a new version (commit first) | `powershell -ExecutionPolicy Bypass -File .\deploy\deploy.ps1` |
| Change password / Grok key / webhook | `powershell -ExecutionPolicy Bypass -File .\deploy\set-secrets.ps1` |
| Status, approve a strategy, reset kill switch | `powershell -ExecutionPolicy Bypass -File .\deploy\remote.ps1 strategy approve 3` |
| Recent logs / restart | `...\deploy\remote.ps1 logs` · `...\deploy\remote.ps1 restart` |

What keeps it alive: Docker starts on boot, every container has `restart: unless-stopped`,
the supervisor restarts individual services, the database is backed up nightly
(`/opt/trading-ai/backups`, 14 days), and security updates install automatically.
The dashboard is HTTPS-only behind Caddy with password login; it is read-only.

## v2: investing and/or trading, three markets, six-role Grok desk

Everything is **paper**: simulated cash, simulated fills, no exchange or broker account anywhere.

**Books.** You pick Investing, Trading or Both, per market: crypto (Kraken, USD), US stocks
(Tiingo, USD) and Indian stocks (NSE, INR, investing only: no free unattended intraday feed). Each
(mode, market) pair is a separate *book* with its own cash, positions, orders, limits, schedule and
history, so a trading exit can never sell investing units. The overview converts INR books at the
latest ECB rate for display only; P&L everywhere is `equity − capital you added`.

**Decision path.** Closed candles (and, for investing, your calendar) create *events* in code. Only
a real candidate creates a decision: Scout → News → Chart → Strategist → Skeptic → Desk Lead
(`src/trading_ai/desk/`). Sizing, stops and allocation are computed in code; the AI can only skip,
defer or shrink. Orders go to the ledger service (`risk/ledger_service.py`), which re-checks every
hard and user limit, simulates the fill (Kraken book walk / IEX quote / NSE official close) and
updates the book in one transaction. Protective stops/targets/time exits are persisted and keep
working when the AI is down or the budget is spent.

**Start (local):**
```bash
.venv/Scripts/python -m pip install -e ".[dev]"
cp .env.example .env            # add XAI_API_KEY and TIINGO_API_KEY (both optional)
.venv/Scripts/trading-ai db-init   # versioned migrations; SQLite is backed up first
.venv/Scripts/trading-ai run       # supervisor: marketdata, risk, orchestrator(desk), api, stocks
```
Open http://127.0.0.1:8000 — first run shows onboarding. Optional Kronos forecasts: see
`docs/KRONOS.md` (separate service, `trading-ai service forecast`).

**Environment variables** (secrets only in `.env` / server env): `XAI_API_KEY` (desk; without it the
desk uses documented deterministic fallbacks), `TIINGO_API_KEY` (US stocks), `DASHBOARD_PASSWORD_HASH_B64`
(required when exposed), optional `LLM_PROVIDER`/`LLM_API_KEY` (free backup model for non-search roles),
`DATABASE_URL`, `FEE_SCHEDULES_PATH`, `FORECAST_POLICY_PATH`.

**Model defaults** (`config/app.yaml` → `desk.roles`): all `grok-4.7`; Scout low; News low (medium
to resolve conflicting reports); Chart, Strategist medium; Skeptic medium (one high re-run on a
material conflict); Lead medium (one high review of unresolved disagreement, else defer). The model
list is validated at startup and shown on the Desk page.

**AI desk provider** (Settings → AI desk, switchable at any time):
- **Grok Bot (default, your Grok plan usage, no API key).** The app POSTs to a Grok Bot *routine* webhook only
  when a decision needs review; the Bot fetches the evidence pack and submits its review through the app's
  MCP endpoint (`/mcp`, its own bearer token, read-pack/submit-review tools only). Usage is kept small: no run
  on quiet markets or when the rules already say skip, one run per 30 min reviews everything waiting, caps of
  24 runs/day and no weekly limit (`desk.grok_bot_*` in `config/app.yaml`). Investing reviews also research politicians'
  disclosed trades, major funds' moves and big-investor deals, and may add *satellite* opportunities (≤ 10% of
  the book, own −15% stop and 180-day limit, never sold by rebalancing). One-time setup: Settings → Grok Bot.
- **xAI API (pay per use)** with per-role effort and USD caps (below). Needs `XAI_API_KEY`.
- **Rules only (no AI)**: code screens, sizes and decides; the strategy the replay evaluates.

**Automatic setup (default).** The first-run screen asks only for an amount. `GET /api/v2/auto-plan` then
decides the books from data: investing in every market with usable data (crypto 30%, stocks share the rest;
markets the amount is too small for are left out; US needs the Tiingo key), trading only for markets whose
trading strategy passed the after-cost evaluation (none has so far, so trading starts off), the pre-upgrade
portfolio joins crypto investing. One button turns it on. "Choose everything myself" opens the step-by-step setup.

**Automatic assets and weights** (`allocation: auto` for investing, `symbols_mode: auto` for trading; *Choose my
own* is one click away in every settings form). Investing picks the biggest, steadiest eligible instruments: a
month's median traded value adjusted for volatility (`sqrt(value) / volatility`); stocks are also spread so picks
do not all move together (return correlation); stablecoins, fiat, wrapped tokens, cash-like funds and listings with
under ~30 days of history are excluded. Weights follow the same score, capped by the hard per-asset limit. The risk
process (`risk/auto_allocator.py`, logic in `modes/auto.py`, code only, no AI) fills an empty list as soon as data
exists and re-checks monthly (or quarterly). A held asset stays while it is in the top 2× count; a dropped one is
put in `phase_out` and sold by the next rebalance. Every check is an `auto_select` decision on the dashboard.
Trading auto-picks the most traded eligible symbols. The marketdata service stores daily candles for the 25 most
traded crypto pairs after each universe refresh (public OHLC) for this ranking.

**Smart-money tips (US).** The `smartmoney` service (`marketdata/smartmoney.py`, read-only, its own tables) reads
US House members' STOCK Act trade reports (disclosures-clerk.house.gov, no key; e-filed PDFs read with a
stdlib parser, scanned paper filings skipped) and, once `SEC_USER_AGENT` (your name and email, asked for by
`deploy\set-secrets.ps1`) is set, the quarterly 13F holdings of the institutions in `smart_money.institutions`
(SEC EDGAR). Per symbol it scores politicians net buying vs selling and institutions adding vs cutting (≥ 10%
in shares, top 150 positions, weighted: Berkshire/Markel/Loews 1.5–2, insurers 1, banks 0.5) over the last 90
days of *disclosure* dates. A tip counts only when politicians plus weighted institutions on its side reach 2
(two members, Berkshire alone, or four banks). Tips multiply an automatic pick's score by at most
±`pick_weight` (30%), strongly tipped symbols join the US candidates, books re-pick at most weekly when the
strong tips change, and the desk sees the numbers (never report text). Both sources are 2–6 weeks old when
public: a tilt, not a signal on its own. Not covered: the Senate (efdsearch.senate.gov refuses automated
clients with an "Access Denied" bot block; it is not worked around) and India (no comparable source).

**Limits scale with the money.** Book settings default to *Auto*: each order ≤ 25% (trading) / 50% (investing)
of that book, minimum order = the market minimum ($0.50 crypto, $1 US fractional, 1 NSE share), minimum
rebalance trade = 1% of the book. *Custom* uses the numbers you enter. Hard order limits are relative too
(`config/market_limits.yaml` → `order_limits`), so a $20 book and a $1M book both work.

**Spending controls (xAI API mode).** Each call reserves its worst case (input estimate + `max_output_tokens` +
expected searches) against `per_decision_usd`, `daily_usd` and `monthly_usd` in one locked
transaction shared by all processes and retries; timeouts stay charged at the estimate. Quiet ticks
create no decision and make zero calls; a replayed event reuses stored agent steps. News is cached
(`news_fresh_minutes_*`). Trading setups that cannot pay 3× the round-trip cost end in code before
any call (see `docs/STRATEGY_EVAL.md`). When the budget is exhausted, new AI-dependent trades are
deferred; investing rules and protective exits keep running.

## Configuration
- `config/app.yaml` — symbols, candle interval, fees/slippage, schedules, desk models/effort/caps, markets.
- `config/risk_limits.yaml` + `config/market_limits.yaml` — HARD limits (read-only, hashed together into
  every decision). Edit by hand, then restart. Book settings in the GUI can only be tighter.
- `config/fee_schedules.yaml` — simulated costs per market, with sources.
- `.env` — secrets and DB URLs (see `.env.example`).

## Known limitations
- Kraken's public OHLC returns only the last 720 candles, so research quality improves as the
  system accumulates its own history (the researcher waits for `min_history_bars`).
- Paper fills assume immediate market orders against a top-10 book snapshot; real fills may differ.
- Schema changes go through `core/migrate.py` (versioned, recorded in `schema_migrations`; new tables
  are additive, legacy tables are never rewritten, SQLite is copied to `data/backups/` first).
- NSE prices are end-of-day only: Indian orders fill at the official close of the first session that
  closes after the order (post-close session). US stock fills use IEX, a single venue, not the NBBO.
- Paper short selling (trading books only) is built but switched off: no market in `config/market_limits.yaml`
  has a `short:` block, because short trades lost after fees and borrowing in the held-out replay
  (`docs/STRATEGY_EVAL.md`). Images from before short selling (commit 9f57fc2 and older) cannot see a short.
  Before rolling back to one: remove every `short:` block, set any book whose "Selling short" is Off back to
  Auto (only an explicit Off is stored, and the old image cannot read it), let the books buy back their shorts (or pause and
  close them), run `trading-ai rollback-check` (or `.\deploy\remote.ps1 rollback-check`) until it passes, and
  put `deploy/rollback/pre-short-market_limits.yaml` in place of `config/market_limits.yaml`.
- Paper pair trades (added 2026-11-23): `config/market_limits.yaml` has a `lab_short:` block for crypto only. It
  lets the Strategy Lab's gate-confirmed pairs findings hold one leg short in `lab:crypto`; every other book,
  including the desk's `trading:crypto`, stays long-only (`short:` is still absent everywhere). Both legs open in one
  ledger transaction or not at all, and close together (a pair stop at `stop_loss_pct` of the pair's money, no
  per-leg stops). Expect few such findings: at 80 bps a side most pairs do not pass the gate. Images from before this
  change refuse a market file with `lab_short:` (they fail to start rather than trade it). To roll back to one:
  switch Lab trading off for crypto and wait until `trading-ai rollback-check` passes (no lab short, no open Lab
  order, no lab cash), then put `deploy/rollback/pre-pairs-market_limits.yaml` in place of
  `config/market_limits.yaml`. Step 10 of `core/migrate.py` only adds nullable columns, which older images ignore.
- The rollback notes above name commits from before this repository was published. They matter only to a server
  that ran those older versions; a fresh install has nothing to roll back to.
- Exchange holidays are not modelled: on a holiday no new prices arrive, so orders simply wait.
- Grok sentiment depends on what the model knows; without live search it may be stale. It can
  only reduce exposure, never increase it.
