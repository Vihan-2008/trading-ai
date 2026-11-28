#!/bin/sh
# Real-money executor: setup on the server (docs/LIVE_RUNBOOK.md, sections 1-4). Typed by the owner over SSH:
#
#   sudo sh /opt/trading-ai/deploy/live/install.sh --dry-run   # what it would do; changes nothing
#   sudo sh /opt/trading-ai/deploy/live/install.sh
#
# Safe to run again. It never edits the limits file (it copies the all-off template only when there is none), never
# rewrites live.env, the journal or the sell codes, and never starts the executor: you start it with live.sh.
# It works on both server kinds: PostgreSQL (docker-compose.yml) and the small server's SQLite
# (docker-compose.small.yml), detected the way the normal deploy picks them (COMPOSE_FILE in /opt/trading-ai/.env).
set -eu

# The paths can be overridden only so the tests can run this script against stubs (tests/test_live_scripts.py).
APP=${TRADING_AI_DIR:-/opt/trading-ai}
ETC=${LIVE_ETC_DIR:-/etc/trading-ai/live}
STATE=${LIVE_STATE_DIR:-/var/lib/trading-ai-live}
MEMINFO=${LIVE_MEMINFO:-/proc/meminfo}
LIVE_DIR=$APP/deploy/live
DRY=0
case "${1:-}" in
  --dry-run) DRY=1 ;;
  "") ;;
  *) echo "usage: install.sh [--dry-run]" >&2; exit 2 ;;
esac

say() { printf '%s\n' "$*"; }
step() { printf '\n== %s\n' "$*"; }
stop() { printf '\nSTOP: %s\nNothing after this point was changed.\n' "$*" >&2; exit 1; }
run() {
  if [ "$DRY" = 1 ]; then say "  would run: $*"; else "$@"; fi
}

[ "$(id -u)" = 0 ] || stop "run it with sudo"
if [ "$DRY" = 0 ] && [ ! -t 0 ]; then
  stop "type this yourself at an interactive terminal (or add --dry-run to only look)"
fi
cd "$APP" || stop "$APP not found"
[ "$DRY" = 1 ] && say "Dry run: nothing will be changed."

# ------------------------------------------------------------------ what this server runs
step "What this server runs"
services=$(docker compose config --services < /dev/null) || stop "docker compose could not read $APP"
if printf '%s\n' "$services" | grep -qx db; then VARIANT=postgres; else VARIANT=sqlite; fi
say "  database: $VARIANT"
REV=$(head -c 40 REVISION 2>/dev/null || true)
case "$REV" in
  *[!0-9a-f]*|"") stop "REVISION holds no commit id. Deploy the app with deploy.ps1 first." ;;
esac
[ "${#REV}" -eq 40 ] || stop "REVISION holds no commit id. Deploy the app with deploy.ps1 first."
TAG=$(printf '%s' "$REV" | cut -c1-12)
say "  code version: $TAG"
avail=$(awk '/MemAvailable/ {print int($2 / 1024)}' "$MEMINFO")
swap=$(awk '/SwapTotal/ {print int($2 / 1024)}' "$MEMINFO")
say "  memory free: ${avail} MB, swap: ${swap} MB"
if [ "$avail" -lt 150 ] && [ "$swap" -eq 0 ]; then
  stop "less than 150 MB of memory is free and there is no swap"
fi
if [ "$VARIANT" = sqlite ]; then
  docker volume inspect trading-ai_appdata > /dev/null 2>&1 || stop "the volume trading-ai_appdata does not exist"
  app=$(docker compose ps -q app < /dev/null)
  [ -n "$app" ] || stop "the app is not running. Deploy it first."
  docker inspect -f '{{range .Mounts}}{{.Name}}={{.Destination}} {{end}}' "$app" | grep -q 'trading-ai_appdata=/app/data' \
    || stop "the app does not keep its data in trading-ai_appdata at /app/data"
  owner=$(docker compose exec -T app stat -c %u /app/data/trading_ai.db < /dev/null 2> /dev/null) \
    || stop "/app/data/trading_ai.db was not found in the app"
  [ "$owner" = 10001 ] || stop "trading_ai.db belongs to uid $owner, not 10001"
  say "  main database: trading_ai.db in trading-ai_appdata (uid 10001)"
fi

# ------------------------------------------------------------------ 1. group, folders, limits file
step "1. Group, folders and the limits file"
if getent group trading-live > /dev/null; then
  say "  group trading-live exists"
else
  run groupadd --gid 10002 trading-live
fi
run install -d -o root -g trading-live -m 0750 "$ETC" "$ETC/secrets"
if [ "$VARIANT" = sqlite ]; then SMODE=0770; else SMODE=0700; fi
if [ -d "$STATE" ]; then
  say "  $STATE kept as it is ($(stat -c '%u:%g %a' "$STATE"))"
  if [ "$VARIANT" = postgres ] && [ -n "$(find "$STATE" -user 10001 -print -quit)" ]; then
    say "  NOTE: files in $STATE belong to uid 10001 (from the SQLite setup). On PostgreSQL the executor runs as 10002:"
    say "        run  sudo chown -R 10002:10002 $STATE  before starting it."
  fi
else
  run install -d -o 10002 -g 10002 -m "$SMODE" "$STATE"
fi
if [ -f "$ETC/live_limits.yaml" ]; then
  say "  limits file kept as it is"
else
  run install -o root -g trading-live -m 0640 "$APP/config/live_limits.yaml" "$ETC/live_limits.yaml"
  say "  copied the all-off template: every market is off until you edit it"
fi
if [ -f "$ETC/live_limits.yaml" ]; then
  say "  limits file sha256: $(sha256sum "$ETC/live_limits.yaml" | cut -c1-64)"
fi

# ------------------------------------------------------------------ 2-3. database tables and login
step "2. Database login"
write_env() {  # live.env, root:trading-live 0640, written once
  if [ "$DRY" = 1 ]; then say "  would write $ETC/live.env (root:trading-live 0640)"; return; fi
  tmp=$(mktemp "$ETC/.live.env.XXXXXX")
  printf '%s\n' "$1" > "$tmp"
  chown root:trading-live "$tmp"
  chmod 0640 "$tmp"
  mv "$tmp" "$ETC/live.env"
  say "  wrote $ETC/live.env"
}
if [ -f "$ETC/live.env" ]; then
  if grep -q '^LIVE_DATABASE_URL=sqlite' "$ETC/live.env"; then have=sqlite
  elif grep -q '^LIVE_DATABASE_URL=postgresql' "$ETC/live.env"; then have=postgres
  else have=unknown; fi
  [ "$have" = "$VARIANT" ] || stop "$ETC/live.env is for $have but this server runs $VARIANT. It was not changed."
  say "  live.env kept as it is"
fi
if [ "$VARIANT" = postgres ]; then
  if [ "$DRY" = 1 ]; then
    say "  would apply $LIVE_DIR/create-live-role.sql (role once, grants every run)"
  else
    docker compose exec -T db psql -q -v ON_ERROR_STOP=1 -U trading -d trading_ai < "$LIVE_DIR/create-live-role.sql" \
      || stop "the database login could not be set up"
    say "  role trading_live and its grants are in place"
  fi
  if [ ! -f "$ETC/live.env" ]; then
    if [ "$DRY" = 1 ]; then
      say "  would set a new random password for trading_live (through psql's input, never shown)"
    else
      pw=$(openssl rand -hex 24)
      printf "ALTER ROLE trading_live PASSWORD '%s';\n" "$pw" \
        | docker compose exec -T db psql -q -v ON_ERROR_STOP=1 -U trading -d trading_ai > /dev/null \
        || stop "the password could not be set"
    fi
    write_env "LIVE_DATABASE_URL=postgresql+asyncpg://trading_live:${pw:-}@db:5432/trading_ai"
    pw=""
  fi
else
  say "  SQLite has no database logins: the executor gets the app's rights over its data volume"
  [ -f "$ETC/live.env" ] || write_env "LIVE_DATABASE_URL=sqlite+aiosqlite:////app/data/trading_ai.db"
fi

# ------------------------------------------------------------------ 4. build and check
step "3. Build the executor and check the limits file"
if [ "$VARIANT" = sqlite ]; then
  set -- -f "$LIVE_DIR/docker-compose.live.yml" -f "$LIVE_DIR/docker-compose.live.sqlite.yml"
else
  set -- -f "$LIVE_DIR/docker-compose.live.yml"
fi
run env LIVE_IMAGE_TAG="$TAG" docker compose -p trading-live "$@" build live
run env LIVE_IMAGE_TAG="$TAG" docker compose -p trading-live "$@" run --rm --no-deps live trading-ai-live check-config
if [ "$DRY" = 1 ]; then
  say "  would write $ETC/deploy.env (root 0600): LIVE_IMAGE_TAG=$TAG, LIVE_DB_VARIANT=$VARIANT"
else
  tmp=$(mktemp "$ETC/.deploy.env.XXXXXX")
  printf 'LIVE_IMAGE_TAG=%s\nLIVE_DB_VARIANT=%s\n' "$TAG" "$VARIANT" > "$tmp"
  chown root:root "$tmp"
  chmod 0600 "$tmp"
  mv "$tmp" "$ETC/deploy.env"
fi

step "Done. The executor is not running yet."
say "Next, on this server:"
say "  1. Start it (every market is still off, so it records nothing yet):"
say "       sudo sh $LIVE_DIR/live.sh up"
say "  2. Switch one market on at the shadow stage and set its caps (docs/LIVE_RUNBOOK.md, section 2), then restart:"
say "       sudo nano $ETC/live_limits.yaml"
say "       sudo sh $LIVE_DIR/live.sh restart"
say "  3. Set the sell codes:  sudo sh $LIVE_DIR/live.sh cli set-sell-code all"
say "The dashboard's Real money page ticks each step off by itself. Nothing here can send a real order."
