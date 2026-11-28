#!/bin/sh
# Reads KEY=VALUE lines on stdin and writes them into /opt/trading-ai/.env (replacing existing keys).
# Used by set-secrets.ps1 so secrets travel over SSH stdin, never on a command line.
set -eu
ENV=/opt/trading-ai/.env
umask 077
touch "$ENV"
while IFS= read -r line || [ -n "$line" ]; do
  line=$(printf '%s' "$line" | tr -d '\r\357\273\277')  # strip Windows CR / UTF-8 BOM
  [ -z "$line" ] && continue
  key=${line%%=*}
  case "$key" in
    XAI_API_KEY|LLM_PROVIDER|LLM_API_KEY|LLM_MODEL|DASHBOARD_PASSWORD|DASHBOARD_PASSWORD_HASH_B64|ALERT_WEBHOOK_URL|HEALTHCHECKS_PING_URL|GEMINI_API_KEY|GEMINI_MODEL|ALPHA_VANTAGE_API_KEY|NEWSDATA_API_KEY|TIINGO_API_KEY|SEC_USER_AGENT|TELEGRAM_BOT_TOKEN|TELEGRAM_CHAT_ID|PIPELINE_DB_PATH|KRAKEN_PIPELINE_BUDGET_DB_PATH|KRAKEN_LIVE_BUDGET_DB_PATH|LIVE_FEED_BUDGET|LLM_BUDGET_DB_PATH) ;;
    *) echo "refusing unknown key: $key" >&2; exit 1 ;;
  esac
  grep -v "^${key}=" "$ENV" > "$ENV.tmp" || true
  printf '%s\n' "$line" >> "$ENV.tmp"
  mv "$ENV.tmp" "$ENV"
done
chmod 600 "$ENV"
echo "secrets updated"
