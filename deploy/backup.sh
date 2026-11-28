#!/bin/sh
# Nightly database backup (PostgreSQL or, in small-server mode, SQLite).
# Installed as a cron job by remote-deploy.sh:
#   15 3 * * * cd /opt/trading-ai && ./deploy/backup.sh >> backups/backup.log 2>&1
#
# Every docker command reads stdin from /dev/null. `docker compose exec` otherwise consumes the caller's stdin: when
# this script was called from a script that was itself being read from stdin (`bash < script`), it swallowed the rest
# of that script, which then silently never ran. Cron gives no such stdin, so nightly runs were not affected.
set -eu
# Backups hold the full ledger: create files readable by the owner only.
umask 077
mkdir -p backups
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
if docker compose config --services < /dev/null | grep -qx db; then
  OUT="backups/trading_ai-$STAMP.dump"
  docker compose exec -T db pg_dump -U trading -d trading_ai -Fc < /dev/null > "$OUT"
else
  OUT="backups/trading_ai-$STAMP.db"
  # Online copy, then an integrity check of the COPY before it leaves the container. A failed check stops here.
  docker compose exec -T app python -c "import sqlite3; s = sqlite3.connect('/app/data/trading_ai.db'); d = sqlite3.connect('/app/data/backup.db'); s.backup(d); r = d.execute('pragma integrity_check').fetchone()[0]; d.close(); s.close(); raise SystemExit(0 if r == 'ok' else 'backup integrity check failed: ' + r)" < /dev/null
  docker compose cp app:/app/data/backup.db "$OUT" < /dev/null
  chmod 600 "$OUT"
  docker compose exec -T app rm -f /app/data/backup.db < /dev/null
fi
# The real-money executor's private journal (only if it was ever set up). Online copy with Python's sqlite3 backup.
if [ -f /var/lib/trading-ai-live/journal.db ]; then
  python3 -c "import sqlite3, sys; s = sqlite3.connect('file:/var/lib/trading-ai-live/journal.db?mode=ro', uri=True); d = sqlite3.connect(sys.argv[1]); s.backup(d); d.close(); s.close()" "backups/live-journal-$STAMP.db" < /dev/null     && chmod 600 "backups/live-journal-$STAMP.db" || echo "live journal backup FAILED (the database backup above is fine)"
fi
find backups -name 'live-journal-*' -mtime +14 -delete
# keep 14 days locally
find backups -name 'trading_ai-*' -mtime +14 -delete
echo "backup ok: $OUT"
