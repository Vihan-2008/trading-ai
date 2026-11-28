#!/bin/sh
# Pings Healthchecks.io ONLY when the public site answers 200 on /healthz.
# A dead VM stops the pings. A 502 or any other failure withholds the ping. Either way
# Healthchecks.io sees no ping and sends the alert.
# The ping URL is a secret: it is read from .env and never printed or logged.
set -u
ENV_FILE="${ENV_FILE:-/opt/trading-ai/.env}"
read_key() { grep "^$1=" "$ENV_FILE" 2>/dev/null | head -1 | cut -d= -f2-; }

PING=$(read_key HEALTHCHECKS_PING_URL)
if [ -z "$PING" ]; then
  echo "healthcheck: not configured"
  exit 0
fi
HEALTHZ="${PUBLIC_HEALTHZ_URL:-https://$(read_key DOMAIN)/healthz}"

code=$(curl -s -o /dev/null -w '%{http_code}' -m 20 "$HEALTHZ" 2>/dev/null || echo 000)
if [ "$code" = 200 ]; then
  if curl -fsS -m 20 --retry 2 -o /dev/null "$PING" >/dev/null 2>&1; then
    echo "healthcheck: ping sent"
    exit 0
  fi
  echo "healthcheck: ping request failed"
  exit 1
fi
echo "healthcheck: public site returned $code; ping withheld"
exit 0
