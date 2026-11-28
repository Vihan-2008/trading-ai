# Real-money mode: security boundary and architecture (design draft)

Status: Phase 1 is built. A live book can run at most *shadow*: it records what it would send and never sends it.
There is no real broker adapter (only a fake one for tests), and the limits file ships with everything off, so the
app is still paper-only. The later phases below are a design, not code.
Skill followed: `llm-trading-agent-security` (checklist mapped in section 6). Ideas borrowed from
`trader-broker` / `trader-risk`: the order ticket and the human approval step.

## 0. Summary of the decision

1. **A separate `live` executor process in its own container and its own compose project.** It is the only
   code that holds broker keys and the only code that can send an order. The main app (supervisor and all
   its services, the API, the desk) stays paper-only and keeps `TRADING_MODE = "paper"`.
2. **The desk never learns that live exists.** Live books *mirror* the fills of a paper book, scaled down
   and clamped by hard caps. The LLM gets no new tool, no new prompt content and no new table to write.
3. **The main database is treated as untrusted input by the executor.** Today every service except the
   orchestrator connects as the Postgres superuser, so the database cannot protect real money. The executor
   keeps its own private journal (orders, fills, positions, cap counters, approvals, arming) on a volume
   only it mounts, and publishes a read-only copy to the main database for the dashboard.
4. **Rows in the main database can only stop or shrink live trading, never start or grow it.** Halt requests
   and the kill switch are honoured. One kind of row can sell: a sell request for a single live book that
   carries a one-time code from the owner's authenticator, checked by the executor against a secret kept only
   in its private files. Without a valid code the row does nothing. Everything that enables, raises, approves
   or resumes is a human command typed on the server.
5. **Four stages per live book: off, shadow, approve-each, autonomous.** The effective stage is the lowest
   of: what the code supports, what the human-edited limits file allows, what the human armed, and what a
   halt allows. A code deploy alone changes none of these upward.
6. **Hard caps bound the worst case.** If everything except the executor and its files were compromised,
   the loss is bounded by `live_limits.yaml` (order size, daily volume, deployed capital, daily and total
   loss). Withdrawal-disabled, IP-restricted keys bound the case where the executor itself is compromised.
7. **By the app's own evidence, no trading book passes the readiness gate today.** Phase 1 (shadow) is
   worth building now; arming a trading book for real money is not justified until a book passes.

## 1. Process and key boundary

### 1.1 Why not inside the risk/ledger service

`docker-compose.yml` runs one `app` container. The supervisor starts every service as a child process with
the same `env_file: .env`. Any key given to the risk service is readable by the desk, the API and the
orchestrator. So the sender must be a different container with a different secret mount.

### 1.2 Layout

New package `src/trading_ai/live/` (not under `execution/`, which stays `{__init__, paper}`):

| module | role |
|---|---|
| `live/settings.py` | `LiveSettings`: paths to limits, secrets and journal. Not part of `core/settings.py`. |
| `live/limits.py` | Loads and hashes `live_limits.yaml`. Read only. |
| `live/journal.py` | The private store (schema, transactions). The only code that changes live money state. |
| `live/mirror.py` | Reads paper fills from the main DB, builds live order proposals. Pure sizing functions. |
| `live/gate.py` | Deterministic pre-send checks against the caps. Pure. |
| `live/lifecycle.py` | Order state machine, submit, unknown resolution, fill application. |
| `live/recon.py` | Startup and periodic reconciliation against the broker. |
| `live/readiness.py` | Computes the readiness report for a book. |
| `live/broker/base.py` | The adapter interface (section 3.6). |
| `live/broker/fake.py` | Fake broker with fault injection, for tests and shadow. |
| `live/broker/<venue>.py` | One real adapter per market slot, added from Phase 3. |
| `live/project.py` | Writes the read-only projection to the main DB. |
| `live/cli.py` | `trading-ai-live` console script (separate entry point from `trading-ai`). |

The executor may import `core`, `markets` and `portfolio.signed`. It has its own gate and does not import
`risk` (the paper ledger). It must not import `agents`, `llm`, `orchestrator`, `desk`, `strategies`, `research`, `lab`,
`forecast`, `api` or `supervisor`. Nothing outside `live/` may import `trading_ai.live`.

`live` is **not** added to `SERVICES` in `cli.py`, so the supervisor cannot start it.

### 1.3 Deployment

- **Setup scripts (typed by the owner over SSH, never run by a deploy):** `deploy/live/install.sh` does the once-only
  setup (group, folders, all-off limits template, database login, build from the deployed `REVISION`, config check)
  and never starts the executor; `deploy/live/live.sh` runs `up`, `restart`, `down`, `logs`, `check`, `upgrade` and
  `cli <command>`. Only `upgrade` builds; the chosen image tag is recorded in `/etc/trading-ai/live/deploy.env`.
- **Small server (SQLite):** the executor runs as uid 10001 / gid 10002 through the overlay
  `deploy/live/docker-compose.live.sqlite.yml`, mounting the app's `trading-ai_appdata` volume to open the main
  `trading_ai.db` beside the paper ledger; there is no restricted role on SQLite. The state folder is 10002:10002
  0770 there (0700 on PostgreSQL). Memory is capped at 192 MB with a raised OOM score.
- New file `deploy/live/docker-compose.live.yml`, run as a **separate compose project**
  (`docker compose -p trading-live -f deploy/live/docker-compose.live.yml up -d`). The normal deploy runs
  `docker compose up -d --build --remove-orphans` on the main project and never touches the live project.
- The live image is tagged by commit (`trading-ai-live:<git sha>`) and built by the human on the server.
  A normal deploy rebuilds the main image only. The executor keeps running the code the human last chose.
- Container hardening: its own uid (10002), read-only root filesystem, `cap_drop: ALL`,
  `no-new-privileges`, no published ports, no `env_file: .env`.
- Mounts:
  - `/etc/trading-ai/live/` read-only: `live_limits.yaml` and `secrets/`. Owner `root`, group `trading-live`
    (gid 10002, the container's group), directories 0750, files 0640. The container can read them and
    cannot change them; the main container's user (uid 10001) cannot read them.
  - `/var/lib/trading-ai-live/` read-write, owned by uid 10002, mode 0700: the journal. Nothing else mounts
    it. Added to `backup.sh`.
- Journal access: SQLite in WAL mode with `synchronous=FULL`. Exactly one executor process runs (it holds
  an exclusive lock file and a second one refuses to start). The human CLI commands (`arm`, `approve`,
  `allocate`, `halt`, `resume`) run inside the same container with `docker compose exec` and write short
  transactions to the same file through `live/journal.py`; SQLite serialises the writers. The executor
  re-reads arming, approvals and halts from the journal on every loop.
- Database: a new Postgres role `trading_live` with `SELECT` on the tables it mirrors from, and
  `INSERT/UPDATE` only on the `live_view_*` projection tables and `heartbeats`/`incidents`. This is hygiene
  (an executor bug cannot damage paper state). It is not what protects real money.
- `deploy.ps1`, `remote-deploy.sh`, `remote.ps1`, `update-env.sh` and `set-secrets.ps1` get **no** live
  options. The human starts, stops, arms and upgrades the executor by hand over SSH. A runbook
  (`docs/LIVE_RUNBOOK.md`) lists the exact commands.

Not verified by me: how `--remove-orphans` treats containers of another compose project on the same host
(it should ignore them, because orphans are matched by project name). Check once on the server in Phase 1
with a dummy container before relying on it.

### 1.4 Keys

All of this is done by the owner. The assistant never creates, reads, enters or moves a key.

- One API key per market slot, used by nothing else.
- Permissions: query and trade only. **Withdrawal, transfer, funding and staking permissions off.**
- IP allow-list at the broker: the server's static address only.
- A dedicated account or sub-account per market that only the bot trades, funded with no more than
  `max_allocated` (section 4). Manual trades in the same account are read as drift and halt the book.
- Stored as files under `/etc/trading-ai/live/secrets/` and mounted as files. Never in `.env`, never in
  the main container, never in the repo, never passed on a command line.
- The executor reads them once at start into `SecretStr`, never logs them and redacts them from every
  error (the same rule `settings.py` already states for the news keys).
- Start-up self-check: where the broker has an endpoint that reports a key's permissions, the adapter calls
  it and refuses to start unless the reported set equals an exact allow-list (query, trade). Any extra
  permission is a refusal, whatever it is called. Where it has none, `live_limits.yaml` must carry
  `key_scope_attested: true` for that market.
- Final kill switch that does not depend on our code: disable the key at the broker.

## 2. Money separation

### 2.1 Live books are not rows in `books`

Decision: live state lives in the executor's private journal, in its own tables. It is never stored in
`books`, `book_positions`, `paper_orders` or `paper_fills`. Reasons found in the code:

- `process_orders` and `mark_books` in `ledger_service.py` act on every row. A live order in
  `paper_orders` would be paper-filled, and a rolled-back image would do so without any check.
- `ensure_book` creates any book id on request, and the API's contribute, transfer and control endpoints
  accept arbitrary ids. Paper cash could be "transferred" into a live book.
- `split_book("live:trading:crypto")` returns market `trading:crypto`, which is not in `CATALOG`.
- Cap counters kept in the shared database could be reset by deleting rows.

Extra guard: the paper ledger and `modes/requests.py` refuse any id starting with `live:` (structural
reject, with a test).

### 2.2 Names and accounts

- Live book ids: `live:trading:crypto`, `live:investing:crypto`, `live:trading:us`, `live:investing:us`,
  `live:investing:in`. There is no `live:trading:in` (`trading_allowed: false`, end-of-day data only) and
  no live Lab book in this design.
- Each live book names one paper **source book** (`trading:crypto` for `live:trading:crypto`).
- One **venue account** per market (`acct:crypto`, `acct:us`, `acct:in`). Up to two live books share it.
- Account cash is split into each book's cash plus `unallocated`. Unallocated cash is not tradable.
- The app never moves money in or out of the broker. The owner deposits at the broker, then records it:
  `trading-ai-live allocate acct:crypto live:trading:crypto 200`. A balance change that no fill and no
  recorded deposit explains is drift (section 3.5).
- Live money is `Decimal`, stored as text. Paper stays on floats, unchanged.
- The dashboard never adds paper and real money into one number.

### 2.3 The identity when the broker is the source of truth

Two checks, both required:

1. **Internal, per live book** (same shape as paper):
   `cash + sum(qty * avg_cost) == net_contributed + realized`, where every term comes only from
   broker-reported fills and human-recorded allocations. Checked after every journal transaction.
2. **External, per venue account**, at every reconciliation:
   - for each symbol: `sum over books(qty) == broker position`, within the venue's lot/dust tolerance;
   - `sum over books(cash) + unallocated == broker cash`, within a small tolerance for fee rounding and
     unsettled cash that the adapter reports;
   - no open order at the broker that the journal does not know.

If either fails, the account halts (section 3.5). The journal is never "corrected" automatically to match
the broker; a human runs `trading-ai-live reconcile acct:crypto --accept-broker` after looking at the
difference, which writes explicit adjustment entries.

## 3. Order lifecycle

### 3.1 Where live orders come from: mirroring

The paper path is unchanged: decision, paper order, risk checks, paper fill, all inside the ledger service.
The executor polls committed `paper_fills` of each live book's source book (cursor kept in the journal).

- **Entry** (paper fill with `effect == "open"`, side buy):
  `target = paper_fill.notional / paper_equity * live_equity`, then clamped by every cap in section 4.
  If the clamped size is below the venue minimum, the proposal is recorded as `skipped_too_small`.
- **Exit** (paper fill that reduces the position): the live book sells the same *fraction* of its own
  position that paper closed. Exits are reduce-only and are never blocked by entry caps.
- **Exits are never dropped.** They do not go stale. If one could not be sent (executor down, ticket not
  approved, broker error) it stays queued and is re-priced at send time. In addition, after every
  reconciliation the executor compares levels: if the paper source book is flat in a symbol and the live
  book still holds it, a reduce-only exit is queued. This level check is what guarantees a real position
  is not left open after paper closed it.
- **What is not mirrored.** Real money and paper money are separate (owner's decision, 2026-11-28): nothing
  a person does to a paper book touches real money. A paper Sell all (`exit_flatten`), Reset or Remove is not
  copied and does not halt the live book. The live book keeps what it holds: those holdings are marked
  *kept* in the journal, and no paper exit or level check sells a kept holding. Only a real-money sale
  (section 5.6, or `trading-ai-live flatten`) sells them. A paper fill while the source book is paused or
  disabled is not copied either, without a halt. New paper trades after that are copied as usual. Paper
  contributions and transfers never change live allocation.
- Only long, unlevered spot/delivery positions. Paper shorts and Lab pair trades are never mirrored.
- Only fields with fixed types are read from the paper row: symbol, side, qty, notional, effect, ids.
  Symbols must be on the live allow-list in `live_limits.yaml`. No text field is read.
- An **entry** proposal older than `max_proposal_age_s` is recorded as `stale` and not sent (default 120 s
  for crypto, 15 minutes in session for US; for India the proposal is valid for the next session only).
- No new entries while the main database is unreachable or the paper risk service's heartbeat is stale.
- A buy may not exceed the live book's settled cash as reported by the broker.

Residual risk, stated plainly: whoever can write the main database (today, any code in the main container)
can cause allow-listed purchases up to the caps, and can cause the bot to sell positions it holds by
forging exit fills or making the paper book look flat. They cannot exceed the caps, buy other symbols,
withdraw, or approve tickets in the approve stage. The caps are sized for exactly this case. A compromised
main app can also misuse a sell code at the moment the owner types it, for that one book only.

Rejected alternative: letting the desk write live intents. It gives the LLM a direct path to real money
and a reason to carry live state in prompts.

### 3.2 What real execution means per market

| | Crypto | US stocks | India stocks |
|---|---|---|---|
| Data today | Kraken public REST, order book | Tiingo end of day + IEX quotes | NSE bhavcopy, end of day only |
| Live books | trading, investing | trading, investing | investing only |
| When orders go | any time | regular session only | next session after the decision |
| Order type | limit, immediate-or-cancel, priced through the touch by a capped collar | day limit, collared to the broker's quote | day limit, collared around the last official close |
| Price for the collar | executor's own broker quote, cross-checked with the DB price | same | last close (no intraday feed); the broker quote if the adapter has one |
| Product | spot, no margin | cash, no margin, no short, no options | delivery, no intraday or leveraged product, whole shares |
| Costs seen in evals | 1.64% round trip (taker) | per fee schedule | per fee schedule |

India consequences the owner should accept before any live India book: a live fill will differ from the
paper closing-price fill, sometimes by a lot, and an order may not fill at all. Shadow mode for India
checks each would-be order against the next session's high and low from the bhavcopy.

No market orders anywhere. `LiveOrderRequest.limit_price` is a required field.

### 3.3 States

```
proposed -> shadow_logged                                   (shadow stage: terminal, nothing sent)
proposed -> rejected_by_gate | skipped_too_small | stale    (terminal)
proposed -> awaiting_approval -> approved | approval_expired
approved -> submitting -> open -> partially_filled -> filled
                       \-> rejected_by_broker
                       \-> unknown -> open | filled | cancelled | not_sent
open / partially_filled -> cancel_requested -> cancelled (with any partial fill kept)
```

In the autonomous stage `proposed` goes straight to `approved` once the gate passes.

### 3.4 Exactly-once when the network fails

This cannot be one transaction, so the rule is "write first, never resend, ask before deciding":

1. Build the order and a deterministic client order id:
   `cid = prefix + base32(sha256(book | source_fill_id | leg))[:N]`, formatted by the adapter to the
   venue's rules. `UNIQUE(cid)` in the journal. One source fill can only ever produce one cid.
2. Run the gate. Reserve the order's notional against the daily and deployed caps.
3. **Commit** the row as `submitting` with the cid (journal in WAL mode, `synchronous=FULL`). No lock is
   held across the network call.
4. Send. Outcomes:
   - acknowledged: store the broker order id, state `open`;
   - definite refusal (the broker answered with a rejection): `rejected_by_broker`, release the reserve;
   - anything else (timeout, connection reset, 5xx, crash before the answer): `unknown`.
5. `unknown` is resolved only by asking the broker for that cid (and, as a second source, listing open
   orders and fills since the submit time). Found: continue from the reported state. Not found after the
   quiet period (default 120 s, never shorter than the venue's stated propagation time): `not_sent`.
6. An order is **never resubmitted**, with the same cid or a new one. The opportunity is dropped.
7. While an account has any `unknown` order: no new entries on that account. Exits on other symbols are
   still allowed. An `unknown` older than 15 minutes raises a critical incident.
8. A crash between steps 3 and 4 leaves `submitting`; on restart it is treated exactly as `unknown`.

Fills:

- `live_fills` has `UNIQUE(account, broker_fill_id)`. Partial fills are separate rows, so the paper rule
  `UNIQUE(order_id)` is not reused here.
- The fill row, the position and cash change, and the order's filled quantity commit in one journal
  transaction. A fill seen twice fails the unique constraint and changes nothing.
- Fills are read by polling "fills since cursor" with an overlap window. Streaming is not used in v1.
- Fees charged in another asset are converted by the adapter into the book currency and kept in detail.
- Immediate-or-cancel and day orders mean nothing rests for long. Any open entry order older than its
  time-to-live is cancelled; a cancel that times out is resolved the same way as an unknown submit.

### 3.5 Reconciliation and drift

At start-up, before anything else, and then periodically (crypto every 5 minutes; stocks every 15 minutes
in session and once after the close):

1. Read open orders, fills since the cursor, cash and positions from the broker.
2. Resolve every non-terminal journal order.
3. Run the external identity of section 2.3.
4. Any of the following puts the **account** in `halted_drift`:
   - position or cash mismatch beyond tolerance;
   - a broker order with our cid prefix that is not in the journal;
   - a broker order or fill without our prefix (someone else traded the account);
   - a fill for an order the journal holds as terminal with a different quantity.

Non-trade account events are expected and must not count as drift. The adapter reports the account's
ledger entries since a cursor (`list_account_events`), each with a stable id, and the executor books each
type once (`UNIQUE(account, event_id)`):

| event | booking |
|---|---|
| cash dividend | cash and realized income of the book holding the symbol |
| interest | `unallocated` |
| split, bonus issue | quantity up, cost per unit down, value unchanged; resting stop re-placed at the adjusted price |
| broker charge, tax, fee adjustment | cash down, counted as fees of the book (account-level charges: `unallocated`) |
| fee paid in the traded asset, dust | quantity adjusted within the venue's dust tolerance |
| deposit or withdrawal made by the owner | `unallocated` changes; nothing is tradable until `allocate` |
| merger, delisting, anything unrecognised | halt the book and alert; a human books it with `reconcile` |

Only a difference that remains after these entries is drift.

`halted_drift` means: cancel our open entry orders, send nothing more (not even exits, because the position
is uncertain), raise a critical incident and alert. Stops that already rest at the broker stay. Only
`trading-ai-live reconcile ... --accept-broker` followed by `resume` clears it.

The executor does not start trading until the first reconciliation has passed.

### 3.6 Broker adapter interface

Per-market slots: `crypto`, `us`, `in`. No broker is assumed; Kraken is only the likely first candidate for
`crypto` because its public data is already used. An adapter must provide:

| capability | required | notes |
|---|---|---|
| `submit_limit(order, cid)` | yes | accepts a client order id and enforces its uniqueness, or returns it on queries |
| `get_order(cid)` | yes | lookup by client id, or a complete order list since a time that includes the client id |
| `list_open_orders()` | yes | |
| `list_fills(since)` | yes | each fill has a stable id, quantity, price, fee, fee asset |
| `cancel(order)` | yes | |
| `balances()`, `positions()` | yes | for reconciliation; cash split into settled and unsettled |
| `list_account_events(since)` | yes for stocks | dividends, splits, charges, deposits; stable ids |
| `quote(symbol)` | yes for crypto and US | the executor's own price for the collar |
| `instrument(symbol)` | yes | lot size, tick size, minimum order |
| immediate-or-cancel / day time-in-force | yes | |
| `key_scope()` | optional | lets the executor verify withdrawal is off |
| `resident_stop` | optional | a stop that rests at the broker (section 5.4) |
| `dead_man_switch` | optional | broker cancels everything if the executor stops calling |
| `session_needs_daily_login` | flag | if true, a human logs in each day; the executor never automates it |
| `ALLOWED_ENDPOINTS` | yes | fixed set, tested, with no withdrawal, transfer or funding endpoint |

An adapter that cannot do the required rows is not eligible, whatever else it offers.

## 4. Hard caps: `live_limits.yaml`

- The effective file is server-local: `/etc/trading-ai/live/live_limits.yaml`, root-owned, mounted
  read-only into the executor only. It is not in the deploy tarball, so a deploy cannot change it.
- The repo ships `config/live_limits.yaml` as a template with **everything off and every cap zero**. A test
  asserts that. If it were ever used by mistake, nothing could trade.
- Nothing in `src` writes it (the existing write test is extended to this file name).
- Its SHA-256 is stored on every live decision in the journal, next to the existing risk limits hash.
- Changes take effect only after an executor restart, and a changed hash cancels the arming (section 5).
- `risk_limits.yaml`, `market_limits.yaml` and `app.yaml` are not touched, so `test_rollback_config.py`
  keeps passing.

Shape and proposed defaults (the owner sets the real values; pick amounts you could lose entirely):

```yaml
version: 1
markets:
  crypto:
    enabled: false               # human sets true
    max_stage: off               # off | shadow | approve | autonomous
    adapter: null                # e.g. the crypto adapter's name, once chosen
    key_scope_attested: false
    currency: USD
    max_allocated: 250           # capital the bot may hold in this account
    max_order_notional: 25
    max_orders_per_day: 6
    max_buy_notional_per_day: 100
    max_deployed: 250            # positions at cost + open buy orders
    max_daily_loss: 15           # realized + unrealized since day start -> halt new entries
    max_total_loss: 50           # since arming -> halt and disarm
    max_consecutive_losses: 4    # losing round trips in a row -> halt new entries
    max_collar_bps: 30           # how far through the touch a limit may be priced
    max_quote_age_s: 10
    max_price_disagreement_bps: 100   # broker quote vs main-DB price
    max_proposal_age_s: 120
    max_broker_errors_per_10min: 5    # -> halt
    stop_loss_pct: 0.05          # resident stop below the executor's own fill price (trading books)
    books:
      "live:trading:crypto":   { symbols: [BTC-USD, ETH-USD] }
      "live:investing:crypto": { symbols: [BTC-USD, ETH-USD] }
  us:      # same keys; proposed: allocated 500, order 50, per day 150, daily loss 25, total loss 75
  in:      # same keys; INR; proposed: allocated 25000, order 2000, per day 6000, daily loss 1000,
           # total loss 3000; books: only live:investing:in
```

Rules:

- Live size = min(mirrored size, every cap). Any multiplier that comes from the database or from the AI is
  clamped to at most 1. Nothing outside this file can raise a cap.
- Symbols are an explicit list per live book. The paper `all_liquid` rule does not apply to live.
- A missing key, an unknown key or a parse error makes the executor refuse to start.
- Cap counters live in the private journal, so they cannot be reset from the main database.
- Breach behaviour: daily loss, consecutive losses or error rate stop new entries until a human runs
  `resume`; total loss also cancels the arming. Positions and resting stops are kept in every case.

## 5. Enabling path

### 5.1 Stages per live book

| stage | what happens | orders reach a broker |
|---|---|---|
| `off` | executor ignores the book | no |
| `shadow` | orders are built, gated, priced and logged as `shadow_logged` | no |
| `approve` | each order waits for a human approval typed on the server | yes, one by one |
| `autonomous` | orders that pass the gate are sent | yes, within caps |

Effective stage = the lowest of:

1. `MAX_SUPPORTED_STAGE` compiled into the executor image (`shadow` until Phase 4);
2. `max_stage` in the server-local limits file (edited by the human as root);
3. the arming record for the book (below);
4. `off` for entries if the book or account is halted.

### 5.2 Arming

`docker compose -p trading-live exec live trading-ai-live arm live:trading:crypto --stage approve`

- Needs an interactive terminal (`isatty`), prints the readiness report, the caps and their hash, the image
  commit and the account balance, then requires the human to type the full phrase
  `ARM live:trading:crypto approve`.
- The record is stored in the private journal and binds: book, stage, limits hash, image commit, time.
- It lapses when the limits hash changes, when the image commit changes, after 30 days, or on a total-loss
  breach. Lapsing drops the book to `shadow`; positions and stops are kept.
- Moving down a stage (`disarm`, `halt`) needs no confirmation phrase.

So going live takes three separate human acts on the server: placing keys, editing the root-owned limits
file, and arming. The desk, the dashboard API, the `/mcp` connector and a code deploy can do none of them.
The assistant will not run `arm`, `approve`, `resume`, `flatten`, `allocate`, `set-sell-code`,
`clear-sell-code` or `unlock-sell`, and never enters a sell code.

### 5.3 Readiness gate (proposed defaults, owner decides)

Computed by `live/readiness.py` and printed by `arm`. `arm` refuses when the gate fails unless the human
adds `--override-gate` and types a second phrase; the override is recorded. The gate is evidence for the
human. It is not the security boundary (its inputs come from the main database).

| step | trading books | investing books |
|---|---|---|
| off -> shadow | none | none |
| shadow -> approve | source paper book: at least 60 days and 30 closed round trips; net result after costs above zero; profit factor at least 1.2; max drawdown at most 10%. Shadow: at least 30 days and 20 shadow orders; median gap between the paper fill price and the executor's own quote no larger than the modelled cost; no critical incident and no identity failure in the last 14 days | at least 90 days of paper operation and 30 days of shadow; no identity failure, no critical incident in 14 days; shadow orders within the modelled cost. Profit is not a criterion: an investing book holds the market |
| approve -> autonomous | at least 20 approved live fills; realized fees plus slippage at most 1.25 times the model; no unresolved unknown order ever; no drift halt in 14 days; the paper book still passes its row above over the trailing 60 days | at least 10 approved live fills; same cost, unknown-order and drift conditions |

Where this leaves the app today: `docs/STRATEGY_EVAL.md` finds no strategy profitable after costs on
held-out data, and the Lab's confirmed findings have a few days of paper history. No trading book passes
"shadow -> approve". That is the gate working as intended.

### 5.4 Approve-each

- The executor stores the ticket (book, symbol, side, quantity, limit price, notional, caps used today,
  source paper fill) as `awaiting_approval` and alerts through the existing alert channel. The alert
  carries no approve link.
- `trading-ai-live approve <id>` shows the ticket and needs the phrase `SEND <id>`. The approval is a row
  in the private journal, so it cannot be forged from the main database.
- Entry tickets expire: crypto 15 minutes; US 15 minutes before the close of the same session; India at the
  next session's cut-off. An expired entry ticket is never sent.
- Exit tickets do not expire. They stay at the top of the list, the alert repeats, and the position keeps
  its broker-resident stop meanwhile. (Owner option: let exits skip approval in the approve stage, since
  they only reduce risk. Recommended yes.)
- The price is re-checked at approval time; if the collar no longer holds the ticket is rejected.

### 5.5 Kill switch, halt, flatten

- **Halt** (book, account or all): no new entries; open entry orders are cancelled; positions stay; stops
  that rest at the broker stay; mirrored exits continue. Sources: the dashboard halt button, the existing
  `KILL_SWITCH` and `TRADING_PAUSED` flags, `trading-ai-live halt`, and every breaker in section 4.
- **Resume** is CLI only, with a typed phrase. Resetting the paper kill switch does not resume live.
- **Flatten** sells real positions. It runs from the CLI (`trading-ai-live flatten <book>`, typed phrase) or
  from the dashboard's Sell all with a valid one-time sell code (section 5.6). Both use the same collared
  limit exits, stop at a deadline, and report what did not fill. It is never automatic: selling everything
  during an outage or bad data can turn a paper problem into a real loss.
- **Executor down**: nothing new is sent. Protection of open positions then depends on broker-resident
  stops. Decision: a live *trading* book may reach `autonomous` only if its adapter has `resident_stop`;
  without it the book is capped at `approve`. When a mirrored exit arrives for a position with a resting
  stop, the executor cancels the stop, confirms the cancel, then sells. The stop price is computed by the
  executor from its own fill price and `stop_loss_pct` in `live_limits.yaml`; no price from the main
  database is used.

### 5.6 Selling from the dashboard

The owner asked for a real Sell button (2026-11-28) and accepted the residual risk in section 3.1.

- **Factor.** Each live book has its own TOTP secret (authenticator app, 6 digits, 30 s), set on the server
  with `trading-ai-live set-sell-code <book>` and stored only in the executor's private state volume (`/var/lib/trading-ai-live/sell-codes`, mode 0600; the broker `secrets/` mount stays read-only). The
  dashboard sends the plain code in a `live_sell_requests` row; only the executor verifies it. The browser
  computes nothing. Per-book secrets bind the scope: a code for one book is refused for another, and there
  is no "all books" sale from the dashboard.
- **Executor, every loop, regardless of the paper risk heartbeat:**
  1. Read at most 10 pending rows. Accept only a known live book, `sell_all` or `remove`, and `^\d{6}$`.
  2. A `request_key` already in the journal sells nothing more. The row's `code` is blanked once processed.
  3. Refuse, without counting a failure: no sell code set, selling locked, or (from Phase 2) a drift or
     unknown-order halt.
  4. Accept time steps -2 to +1 around the executor's clock, and only a step newer than the last one used for
     that book.
  5. A code matching one of the 10 earlier steps, or an already-used step, is `expired` and not counted.
     Only a code matching no step counts as a failure.
  6. Five failures in 24 hours across all books lock dashboard selling and halt `all`. `unlock-sell` on the
     server unlocks it.
  7. On success: record the used step and the sale, halt the book for entries ("sold from the dashboard" or
     "removed from the dashboard"), and queue one collared reduce-only exit per held symbol, kept holdings
     included, with leg `sell:<request_key>:<symbol>`.
- **The sale** is time-boxed: 15 minutes for crypto, the session close for US, the next session cut-off for
  India. After that, unfilled exits are cancelled and the result is "partly sold". It never resumes by itself.
  In Phase 1 every exit is recorded as `shadow_logged` at once.
- **Remove** is the same verified sale plus a "removed" halt. The cash stays in the broker account. Using the
  book again needs `resume`; switching it off completely is done in the limits file.
- **Never automatic.** The kill switch, breakers, the dashboard Halt and every paper action never produce a
  `sell:` exit.

## 6. LLM and prompt-injection defences for live

| skill checklist item | how it is met here |
|---|---|
| External data is sanitized before the LLM | unchanged desk defences (`desk/evidence.py` `sanitize` strips and flags outside text, and the desk prompts label it untrusted); plus: news text never reaches the executor at all |
| Spend limits independent of model output | `live_limits.yaml` caps, enforced in the executor, counters in the private journal |
| Simulate before sending | the gate prices the order against the executor's own broker quote and checks the worst-case cost before submit; shadow stage is a standing simulation |
| `min_amount_out` mandatory | every order is a limit order with a required limit price and a capped collar; no market orders |
| Circuit breakers | daily loss, total loss, consecutive losses, broker error rate, drift, unknown order, stale quote |
| Keys from a secret store, never code or logs | file mount into one container, redaction, test for hard-coded secrets extended |
| Private mempool / MEV | not applicable: centralized brokers. The equivalent risk (bad fills) is covered by collars and immediate-or-cancel |
| Slippage and deadlines per strategy | `max_collar_bps`, `max_proposal_age_s`, order time-to-live per market |
| All decisions audit-logged | every proposal, including shadow, skipped, rejected and stale, is a journal row with both limit hashes |

Specific to this design:

- The LLM has no tool, prompt field or table that refers to live. Desk prompts must not include live
  balances, stages or caps (test: `desk/`, `agents/`, `llm/` do not import `live` and do not query
  `live_view_*`).
- News can at most cause a paper trade inside paper limits. The live size is computed by code from numbers
  and then clamped. Text cannot raise it.
- The symbol allow-list is in the root-owned file. A news item cannot introduce a new symbol to live.
- Size multipliers from AI stay at most 1 (existing rule) and are clamped again in the executor.
- The `/mcp` connector keeps its three tools. It gains nothing for live.

## 7. Dashboard

For live the dashboard is read-only plus one action.

Shows (from the `live_view_*` projection, with the time of the last successful reconciliation):

- per live book: stage, armed until, source paper book, halt reason if any;
- caps, their hash, and today's use against each cap;
- positions and cash "as confirmed by the broker at HH:MM", open and unknown orders;
- tickets waiting for approval, with the server command to copy (no approve button);
- readiness report; shadow results next to the paper results they mirror;
- a permanent "Real money" label on every live panel; paper and live totals are never summed.

Does: **Halt live trading** (per book and all). One confirmation dialog with the plain consequence:
"Stops new real-money orders and cancels open ones. Positions are kept. Resuming needs a command on the
server." It writes a halt request row; the executor honours it and reports the result. Also **Sell all** and
**Remove** for one live book, each needing a one-time sell code (section 5.6).

Never does: enable, arm, change stage, approve, resume, edit caps, allocate money, set a sell code, show
account numbers, keys or sell codes.

Auth hardening before any book leaves shadow:

- require `DASHBOARD_PASSWORD_HASH_B64` (refuse the plain-text password option);
- keep the existing CSRF header, same-origin and JSON-only guard on the halt route;
- the projection contains no account identifiers;
- a second factor exists for selling only (section 5.6); nothing on the dashboard can increase risk.

## 8. Changes to `tests/test_safety.py`

Stay as they are:

- AI layers do not import `risk`; `risk` does not import AI or strategies; `fund` is pure.
- `ALLOWED_ENDPOINTS` of `KrakenPublicClient` and its refusal of private endpoints.
- Nothing writes the risk limits file. No hard-coded secrets. Lock file pins.
- `test_trading_mode_must_be_paper`: unchanged. The main app has no live mode at all.

Deliberately changed:

1. `test_no_live_execution_backend`: keep `{__init__, paper}`, and tighten it to fail on any subdirectory
   of `execution/` (today's `glob` would not notice a subpackage).
2. `test_no_real_trading_code` is split in two, both forbidden everywhere except real adapter files
   `live/broker/<venue>.py`:
   - authentication patterns (`/private/`, `API-Sign`, `API-Key`): exception starts in Phase 3;
   - order patterns (`AddOrder`, `CancelOrder`, `create_order`, `place_order`, `submit_order`): exception
     starts in Phase 4.
   `withdraw` (made case-insensitive), `ccxt` and `binance.client` stay forbidden everywhere, including
   `live/`. In Phases 1 and 2 both exception lists are empty and the test behaves as today.

New:

3. Only `live/` imports `trading_ai.live`; `live/` does not import `agents`, `llm`, `orchestrator`,
   `desk`, `strategies`, `research`, `lab`, `forecast`, `api`, `supervisor`.
4. `"live"` is not in `SERVICES`; the supervisor has no reference to the live package.
5. Phases 1 and 2: no file in `live/` imports `httpx`, `aiohttp`, `requests`, `urllib`, `socket` or
   `websockets`, and `live/broker/` contains only `base.py` and `fake.py`. From Phase 3 the network import
   is allowed only in `live/broker/<venue>.py`.
6. Every real adapter declares `ALLOWED_ENDPOINTS`; the test pins the exact set (read-only in Phase 3,
   plus submit and cancel from Phase 4) and fails on any name containing withdraw, transfer, deposit or
   funding. `live/` does not import `trading_ai.risk`.
7. `MAX_SUPPORTED_STAGE` equals the value expected for the current phase (changing it is a visible diff).
8. The checked-in `config/live_limits.yaml` parses to all-off: `enabled: false`, `max_stage: off`, every
   cap zero, no adapter. Nothing in `src` writes any `live_limits` path.
9. Live secret names and the secrets path appear nowhere outside `live/settings.py`; `core/settings.py`
   has no broker or live field; `.env.example`, `docker-compose*.yml` and the deploy scripts contain no
   live secret, no `trading-ai-live` command and no reference to the live compose file.
10. `LiveOrderRequest` requires `limit_price`; no market order type exists in `live/`.
11. API: under `/api/v2/live` the only non-GET routes are halt and sell. The `/mcp` tool names are exactly
    the three that exist today.
14. No file outside `live/` contains `totp`, `otpauth` or the sell-secret file name; the dashboard computes
    nothing from a sell code, and no GET payload, the JARVIS feed or MCP output carries a sell code.
12. The paper ledger and `modes/requests.py` refuse book ids starting with `live:`.
13. `arm`, `approve`, `resume`, `flatten`, `allocate`, `set-sell-code`, `clear-sell-code` and `unlock-sell`
    refuse to run without an interactive terminal.

## 9. Phased build plan

Every phase: full existing suite passes; `ruff` and `mypy` pass; no test opens a network connection (live
tests use `FakeBroker`; add an autouse fixture that fails any socket connect in `tests/`).

**Phase 0: owner homework (no code).** Section 11.

**Phase 1: shadow only.** No network code in `live/`.

- Build: `live/` package, journal, limits loader and hash, mirror and sizing, gate, state machine up to
  `shadow_logged`, `FakeBroker`, readiness report, projection tables (additive migration step),
  dashboard live panel and halt button, `trading-ai-live` CLI (`status`, `halt`, `readiness`), the
  separate compose file, runbook, test changes 1 and 3 to 14. Added 2026-11-28: the verified dashboard sell
  request (section 5.6) and `flatten`, recorded as `shadow_logged`; paper actions keep real holdings.
- Accept when:
  - `MAX_SUPPORTED_STAGE == "shadow"`, and a limits file asking for `approve` still yields shadow;
  - with the template limits file nothing is even shadow-logged;
  - a paper fill in a source book produces exactly one shadow row, also after an executor restart and
    after replaying the same fill twice;
  - a forged paper fill for a symbol off the allow-list, with NaN or negative numbers, or for a `live:`
    book is rejected and recorded;
  - sizes never exceed any cap in property tests with random paper fills and equities;
  - paper results before and after are identical on the fixture database (`scripts/dev_seed.py`);
  - the main image contains no reference to live secrets; the dashboard shows live as read-only.

**Phase 2: full lifecycle on the fake broker.** Still no network code.

- Build: submit, unknown resolution, partial fills, cancel, fill application with `Decimal`, cap
  reservation, breakers, reconciliation, drift halt, `allocate`, `reconcile`, `arm`, `approve`.
- Accept when, with `FakeBroker` fault injection:
  - a timeout after the broker accepted, a timeout before it accepted, and a crash at each point between
    journal commit and acknowledgement each end with exactly one order at the broker or none, never two;
  - duplicate and out-of-order fill reports change the position once;
  - both identities hold after every step of randomized order and fill sequences;
  - a foreign order, a missing fill or a cash difference halts the account and sends nothing more;
  - each cap and each breaker stops entries and never stops exits;
  - an exit that could not be sent is sent later, and a live position whose paper source is flat is closed
    by the level check; a paper `exit_flatten`, Reset or Remove neither halts the live book nor sells, and
    its holdings stay kept until a real-money sale;
  - a dashboard sale sends one collared exit per holding and cancels what is unfilled at its deadline;
  - dividends, splits, charges and deposits are booked once and do not cause a drift halt;
  - a changed limits hash or image commit drops an armed book to shadow.

**Phase 3: read-only adapter for the first market.** Query endpoints only; no submit code.

- Build: `live/broker/<venue>.py` with balances, positions, orders, fills, account events, quote,
  instrument, key scope. The owner creates a query-only key. The authentication-pattern exception of test
  change 2 takes effect.
- Accept when: `ALLOWED_ENDPOINTS` is a pinned read-only set; recorded-response tests cover parsing and
  error redaction; on the server, reconciliation against the real (empty or funded) account passes for a
  week; shadow orders now use the executor's own quotes.

**Phase 4: approve-each for the first market.** First code that can place an order.

- Build: `submit_limit`, `cancel`, resident stop if the venue has it; `MAX_SUPPORTED_STAGE = "approve"`;
  the order-pattern exception of test change 2 takes effect.
- Accept when: all Phase 2 tests pass against the real adapter's request builder through a fake transport;
  the owner, not the assistant, creates the trade-enabled key, arms, and approves the first minimum-size
  order; that order, its fill, fees and the following reconciliation match the broker's own statement.

**Phase 5: autonomous for the first market.** `MAX_SUPPORTED_STAGE = "autonomous"`, only after the gate's
last row passes. Accept when a week in autonomous at the smallest caps shows no unknown order left
unresolved and no drift halt.

**Phase 6: US, then India.** Repeat Phases 3 to 5 per market. India adds next-session orders, whole
shares and, if the chosen broker needs it, the daily human login.

## 10. Rollback to a paper-only image

The main app never holds keys or live state, so rolling the main image back cannot trade and cannot damage
live records. The risk is the opposite one: real positions left with nobody managing them. Procedure:

1. `trading-ai-live halt --all` (no new entries, open entry orders cancelled).
2. Decide about positions, as the owner: keep them (stops resting at the broker stay; you manage them at
   the broker), `trading-ai-live flatten <book>`, or the dashboard's Sell all with a sell code.
3. `trading-ai-live rollback-check`: exits 1 while any order is non-terminal or unknown, while
   reconciliation is failing, or while positions exist and `--positions-acknowledged` was not given.
4. Stop the live project (`docker compose -p trading-live down`). The journal volume stays and is backed
   up. If live is being abandoned, disable the key at the broker.
5. Roll the main app back as today. Older images ignore the additive `live_view_*` tables. The three
   config files they read are unchanged.

The existing `trading-ai rollback-check` gets one more blocker, read from the projection only: "live books
report open positions or orders; run the live rollback steps first".

Rolling back only the executor: stop it, start the previous `trading-ai-live:<sha>` image. Because the
arming is bound to the image commit, it starts in shadow and reconciles before anything else. Journal
schema changes are additive and versioned so an older executor refuses a newer journal instead of
misreading it.

## 11. Owner decisions and homework

Decisions only the owner can make:

1. **Brokers** for each slot. For each candidate, confirm from the broker's own documentation that it
   supports every required row of section 3.6.
2. **Rules that depend on where you live and on the broker**: whether the broker accepts you; whether
   API or automated orders are allowed for a retail account and under what conditions; age and account
   requirements; tax treatment and record keeping. I have not asserted any of these.
3. **Cap values** in `live_limits.yaml` (section 4 has small proposed defaults).
4. **Readiness thresholds** (section 5.3) and whether an override may exist at all.
5. **Broker-resident stops required for autonomous trading books?** Recommended yes.
6. **Kill switch behaviour**: halt-only for automatic stops; selling by CLI or by the dashboard with a
   one-time sell code (decided 2026-11-28).
7. **Approval by SSH only?** Recommended for v1. A phone approval path is a new authenticated channel and
   would need its own design. Also: may exits skip approval in the approve stage (recommended yes)?
8. **Which books mirror which**, and the live symbol lists. Recommended start: `live:investing:crypto` or
   `live:trading:crypto` on two symbols, shadow only.
9. **India**: accept next-session execution and fills that differ from paper, or leave India paper-only.
10. **Second factor on the dashboard**: exists for selling only (per-book sell codes, section 5.6).
11. **Go/no-go on building Phase 1 now**, given that no trading book would pass the gate today.

Decided here (not open): the private journal is SQLite on a dedicated volume that only the executor
mounts. The main container holds Postgres superuser credentials, so no table in the shared database can be
protected from it.

Open technical points to settle during the build:

- Host firewall rule limiting the executor's outbound traffic to the database and the broker's hosts.
- The exact unknown-order quiet period per venue, from the venue's documentation.
