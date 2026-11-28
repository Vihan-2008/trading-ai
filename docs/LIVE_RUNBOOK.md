# Real-money executor: runbook (Phase 1, shadow only)

Design: [LIVE_TRADING_DESIGN.md](LIVE_TRADING_DESIGN.md). Every step here is done by the owner over SSH. The normal
deploy never builds, starts or stops the executor, and nothing in the dashboard, the AI desk or the deploy scripts can
do any of these steps.

**What this build can do:** copy each paper trade of a chosen paper book into a *shadow* proposal (the order that would
have been sent, sized and clamped by your caps) and record it in a private journal. **It cannot send an order.** It has
no broker connection, holds no key, and its highest stage is compiled in as `shadow`.

## 1. Install (once)

Deploy the app first (`deploy.ps1`), so `/opt/trading-ai` holds the code and its `REVISION`. Then, over SSH:

```sh
sudo sh /opt/trading-ai/deploy/live/install.sh --dry-run   # shows what it would do; changes nothing
sudo sh /opt/trading-ai/deploy/live/install.sh
```

It works out which server this is (PostgreSQL, or the small server's SQLite), checks memory and the app's data, then:
creates the `trading-live` group and the folders, copies the all-off limits template to
`/etc/trading-ai/live/live_limits.yaml` (only if there is none), sets up the database login (below), builds the executor
image from the deployed commit and checks the limits file. It is safe to run again: it never edits the limits file,
`live.env`, the journal or the sell codes, and it never starts the executor. It refuses to run without an interactive
terminal (except `--dry-run`).

Then start it. With every market off it records nothing yet, and the dashboard's **Set up** checklist ticks
this step off:

```sh
sudo sh /opt/trading-ai/deploy/live/live.sh up
```

**Database login.** On PostgreSQL it creates the restricted role `trading_live` (once) and re-applies its grants every
run, sets a random password through psql's input (never shown) and writes it to `/etc/trading-ai/live/live.env`
(root:trading-live 0640). On SQLite there are no logins: the executor runs as uid 10001 with group 10002 and opens the
app's own `trading_ai.db` in the `trading-ai_appdata` volume, beside the paper ledger. It refuses to start if that file
is missing, so it can never create an empty database by mistake.

## 2. Choose what to copy

Edit the limits file as root. The repo copy is a template with everything off; the executor only reads the server copy,
and a deploy never changes it. For shadow on two crypto symbols, for example:

```sh
sudo nano /etc/trading-ai/live/live_limits.yaml
```

```yaml
  crypto:
    enabled: true
    max_stage: shadow
    max_allocated: 250
    max_order_notional: 25
    max_orders_per_day: 6
    max_buy_notional_per_day: 100
    max_deployed: 250
    max_daily_loss: 15
    max_total_loss: 50
    max_consecutive_losses: 4
    max_collar_bps: 30
    max_quote_age_s: 10
    max_price_disagreement_bps: 100
    max_proposal_age_s: 120
    max_broker_errors_per_10min: 5
    stop_loss_pct: 0.05
    books:
      "live:trading:crypto": { symbols: ["BTC/USD", "ETH/USD"] }
```

Every key must be present; an unknown key or a typo makes the executor refuse to start. Check it with
`sudo sh /opt/trading-ai/deploy/live/live.sh check` (it prints the file's fingerprint and what each market allows).
Changes take effect after `live.sh restart`.

## 3. Start, stop, upgrade

```sh
LIVE="sudo sh /opt/trading-ai/deploy/live/live.sh"
$LIVE up          # start (shadow only)
$LIVE restart     # after editing the limits file
$LIVE logs 50     # the last 50 log lines
$LIVE down        # stop; the journal and the sell codes stay
$LIVE upgrade     # build the commit now in /opt/trading-ai and check it; then run `restart` to switch
```

Only `upgrade` builds. Every other command runs the image that `install.sh` or `upgrade` built and recorded in
`/etc/trading-ai/live/deploy.env`, so a normal deploy never changes the code the executor runs, and it leaves the
executor running (it belongs to another compose project).

The executor is capped at 192 MB of memory and is the first process the kernel stops if the server runs out, so it can
never take the dashboard or the paper ledger down with it.

**SQLite server: restoring a backup.** Run `$LIVE down` before restoring `trading_ai.db`, and `$LIVE up` after. The
executor holds the file open beside the app.

## 4. Database tables

`trading-ai db-init` (run by every normal deploy) creates the read-only projection tables (`live_view_*`),
`live_halt_requests` (migration step 11) and `live_sell_requests` (step 13).

## 5. Set the sell codes

```sh
$LIVE cli set-sell-code all
```

See section 7. The dashboard's Real money page has a **Set up** checklist that ticks off install, start, the limits
file and each sell code by itself, and shows the next command to type.

## 6. Everyday commands

```sh
$LIVE cli status                      # stages, halts, shadow money and positions
$LIVE cli readiness                   # the evidence report for each live book
$LIVE cli halt live:trading:crypto    # stop it (or: halt all). No confirmation needed to stop.
$LIVE cli resume live:trading:crypto  # clear its halts: asks you to type "RESUME live:trading:crypto"
$LIVE cli flatten live:trading:crypto # sell everything it holds: asks you to type "FLATTEN live:trading:crypto"
```

`resume` and `flatten` refuse to run without an interactive terminal.

## 7. Selling from the dashboard (a sell code per portfolio)

The dashboard's **Sell all** and **Remove** on the Real money page need a 6-digit code from an authenticator app on
your phone (Google Authenticator, Microsoft Authenticator, 1Password, and so on). Each live portfolio has its own code.
Without one set, those buttons only show this command.

```sh
$LIVE cli set-sell-code all                   # each switched-on portfolio that has no code yet, one after another
$LIVE cli set-sell-code live:trading:crypto   # type "SET SELL CODE live:trading:crypto", scan the QR code it draws
                                              # with your phone (or type the key shown under it), then type the code
                                              # the app shows to confirm
$LIVE cli clear-sell-code live:trading:crypto # the dashboard can no longer sell that portfolio
$LIVE cli unlock-sell                         # after five wrong codes in 24 hours (see below)
```

- The QR code needs a terminal about 50 columns wide; a narrower one shows only the key and says how wide it must be.
- The key is shown once and stored only in the executor's private folder (`/var/lib/trading-ai-live/sell-codes`,
  readable by the executor alone). Nobody else needs it: not the dashboard, not JARVIS, not Claude.
- A code works once, for about a minute. An old or reused code is refused as expired and does not count as wrong.
- A code is checked by the executor, never by the dashboard. If someone else got into the dashboard they could misuse a
  code at the moment you type it, for that one portfolio only.
- A sale halts the portfolio first, then sells everything it holds, including holdings kept after a paper Reset or
  Sell all. Crypto stops trying after 15 minutes, US stocks at the session close, Indian stocks at the next close;
  whatever is left is shown as "Partly sold". In this version every sale is a shadow record.
- Five wrong codes in 24 hours lock dashboard selling and halt all real money. `unlock-sell` lifts the lock; the
  books stay halted until you `resume` them.

## Sharing real-money status with JARVIS

JARVIS reads the app through its read-only token (`trading-ai jarvis-token new`; the Real money page shows the full
command). Real-money shadow status is not shared until you switch it on in `config/app.yaml`, then deploy:

```yaml
jarvis_feed:
  live_status: true
```

JARVIS then shows the same Set up checklist (the steps and their state; the commands stay on the dashboard).
Setting it back to `false` stops sharing at the next deploy.

## What stops shadow trading by itself

| Signal | Effect | Cleared by |
|---|---|---|
| Halt button on the dashboard | that book (or all) stops new entries | `resume` |
| Sell all or Remove on the dashboard (with a sell code), or `flatten` | that book is sold and stops new entries | `resume` |
| Five wrong sell codes in 24 hours | all books stop new entries; dashboard selling is locked | `unlock-sell`, then `resume all` |
| Paper kill switch or paper trading paused | all books stop new entries (resetting the paper flag does not resume) | `resume all` |
| Daily loss, total loss or losing-streak cap in the limits file | that book stops new entries | `resume` |

Real money and paper money are separate: selling, resetting or removing a paper portfolio by hand never halts or
sells its real-money copy. The copy keeps what it holds (marked kept: no paper exit sells it) until you sell it with
the dashboard's Sell all or `flatten`. New paper trades after that are copied as usual. Paper exits are copied even
while a book is halted (they only reduce what is held).

## Backups

`deploy/backup.sh` (nightly) also copies `/var/lib/trading-ai-live/journal.db` when it exists, into `backups/`.
