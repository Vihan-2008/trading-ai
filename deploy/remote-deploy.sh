#!/bin/sh
# Runs ON the server after the code is uploaded. Usage: remote-deploy.sh <domain>
# Exit code 3 means "dashboard password not set yet" (deploy.ps1 then asks you for it).
set -eu
DOMAIN_ARG="$1"
cd /opt/trading-ai
umask 077

if [ ! -f .env ]; then
  {
    echo "TRADING_MODE=paper"
    echo "POSTGRES_PASSWORD=$(openssl rand -hex 24)"
    echo "AGENT_DB_PASSWORD=$(openssl rand -hex 24)"
    echo "LOG_LEVEL=INFO"
  } > .env
  echo "created .env with random database passwords"
  # Small servers (< 2 GB RAM) use the SQLite variant to save memory.
  mem_kb=$(awk '/MemTotal/ {print $2}' /proc/meminfo)
  if [ "$mem_kb" -lt 2000000 ]; then
    echo "COMPOSE_FILE=docker-compose.small.yml" >> .env
    echo "small server detected (${mem_kb} kB RAM): using SQLite mode"
  fi
fi
grep -v '^DOMAIN=' .env > .env.tmp || true
echo "DOMAIN=${DOMAIN_ARG}" >> .env.tmp
mv .env.tmp .env
chmod 600 .env

if ! grep -Eq '^(DASHBOARD_PASSWORD|DASHBOARD_PASSWORD_HASH_B64)=.+' .env; then  # either form is a valid login
  echo "NEEDS_SECRETS"
  exit 3
fi

chmod +x deploy/*.sh
docker compose up -d --build --remove-orphans
# Caddyfile is a bind mount: Caddy only reads it at start, so restart it to load changes.
docker compose restart web
docker image prune -f >/dev/null 2>&1 || true

# heartbeat every 5 minutes: pings Healthchecks.io only while the public /healthz is 200
cat > /etc/cron.d/trading-ai-healthcheck <<CRON
*/5 * * * * root cd /opt/trading-ai && ./deploy/healthcheck-ping.sh >> /var/log/trading-ai-healthcheck.log 2>&1
CRON

# nightly database backup at 03:15 server time
cat > /etc/cron.d/trading-ai-backup <<CRON
15 3 * * * root umask 077 && cd /opt/trading-ai && ./deploy/backup.sh >> backups/backup.log 2>&1
CRON

printf "waiting for the app"
i=0
until curl -fsS http://127.0.0.1:8000/healthz >/dev/null 2>&1; do
  i=$((i + 1))
  if [ "$i" -gt 90 ]; then
    echo; echo "app did not become healthy; recent logs:"
    docker compose logs --tail 60 app
    exit 1
  fi
  printf "."
  sleep 2
done
echo " ok"
docker compose ps --format 'table {{.Service}}\t{{.Status}}'
