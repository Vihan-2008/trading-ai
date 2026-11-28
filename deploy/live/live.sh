#!/bin/sh
# Real-money executor: everyday commands, typed by the owner over SSH (docs/LIVE_RUNBOOK.md). Run install.sh first.
#
#   sudo sh /opt/trading-ai/deploy/live/live.sh up          start (shadow only: it cannot send an order)
#   sudo sh /opt/trading-ai/deploy/live/live.sh restart     restart, e.g. after editing the limits file
#   sudo sh /opt/trading-ai/deploy/live/live.sh down        stop; the journal and sell codes stay
#   sudo sh /opt/trading-ai/deploy/live/live.sh logs [n]    the last n log lines (default 50)
#   sudo sh /opt/trading-ai/deploy/live/live.sh check       check the limits file
#   sudo sh /opt/trading-ai/deploy/live/live.sh upgrade     build the code now in /opt/trading-ai, then `restart`
#   sudo sh /opt/trading-ai/deploy/live/live.sh cli status  any executor command: status, readiness, halt, resume,
#                                                          flatten, set-sell-code, clear-sell-code, unlock-sell
#
# Only `upgrade` builds. Every other command runs the image that install.sh or upgrade built and checked, so a
# normal deploy never changes the code the executor runs.
set -eu

# The paths can be overridden only so the tests can run this script against stubs (tests/test_live_scripts.py).
APP=${TRADING_AI_DIR:-/opt/trading-ai}
ETC=${LIVE_ETC_DIR:-/etc/trading-ai/live}
LIVE_DIR=$APP/deploy/live
DEPLOY_ENV=$ETC/deploy.env

die() { printf '%s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run it with sudo"
[ -f "$DEPLOY_ENV" ] || die "not installed yet: run  sudo sh $LIVE_DIR/install.sh"
TAG=$(sed -n 's/^LIVE_IMAGE_TAG=//p' "$DEPLOY_ENV")
VARIANT=$(sed -n 's/^LIVE_DB_VARIANT=//p' "$DEPLOY_ENV")
case "$TAG" in *[!0-9a-f]*|"") die "$DEPLOY_ENV: bad LIVE_IMAGE_TAG" ;; esac
case "$VARIANT" in sqlite|postgres) ;; *) die "$DEPLOY_ENV: bad LIVE_DB_VARIANT" ;; esac

compose() {
  if [ "$VARIANT" = sqlite ]; then
    LIVE_IMAGE_TAG=$TAG docker compose -p trading-live -f "$LIVE_DIR/docker-compose.live.yml" \
      -f "$LIVE_DIR/docker-compose.live.sqlite.yml" "$@"
  else
    LIVE_IMAGE_TAG=$TAG docker compose -p trading-live -f "$LIVE_DIR/docker-compose.live.yml" "$@"
  fi
}

have_image() {
  docker image inspect "trading-ai-live:$TAG" > /dev/null 2>&1 \
    || die "the image trading-ai-live:$TAG is missing. Run  sudo sh $LIVE_DIR/live.sh upgrade"
}

cmd=${1:-}
[ $# -gt 0 ] && shift
case "$cmd" in
  up)
    have_image
    compose up -d --no-build live
    echo "Started (shadow only). The dashboard's Real money page shows it within a minute." ;;
  restart)
    have_image
    compose up -d --no-build --force-recreate live ;;
  down)
    compose down ;;
  logs)
    n=${1:-50}
    case "$n" in *[!0-9]*|"") die "logs takes a number of lines" ;; esac
    compose logs --no-color --tail "$n" live ;;
  check)
    have_image
    compose run --rm --no-deps live trading-ai-live check-config ;;
  upgrade)
    REV=$(head -c 40 "$APP/REVISION" 2>/dev/null || true)
    case "$REV" in *[!0-9a-f]*|"") die "$APP/REVISION holds no commit id. Deploy the app first." ;; esac
    [ "${#REV}" -eq 40 ] || die "$APP/REVISION holds no commit id. Deploy the app first."
    TAG=$(printf '%s' "$REV" | cut -c1-12)
    compose build live
    compose run --rm --no-deps live trading-ai-live check-config
    tmp=$(mktemp "$ETC/.deploy.env.XXXXXX")
    printf 'LIVE_IMAGE_TAG=%s\nLIVE_DB_VARIANT=%s\n' "$TAG" "$VARIANT" > "$tmp"
    chown root:root "$tmp"
    chmod 0600 "$tmp"
    mv "$tmp" "$DEPLOY_ENV"
    echo "Built and checked $TAG. Run  sudo sh $LIVE_DIR/live.sh restart  to switch to it." ;;
  cli)
    [ $# -gt 0 ] || die "usage: live.sh cli <command> [args]"
    have_image
    compose exec live trading-ai-live "$@" ;;
  *)
    die "usage: live.sh up | restart | down | logs [n] | check | upgrade | cli <command> [args]" ;;
esac
