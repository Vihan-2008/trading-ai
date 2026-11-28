#!/bin/sh
# Proves the proxy recovers when the app restarts, WITHOUT restarting the proxy.
# Uses only temporary containers and a temporary network. Production is never touched.
# Usage (on the server): sh /opt/trading-ai/deploy/verify-proxy-recovery.sh
# Exit 0 = recovered with no proxy restart. Exit 1 = failed. Always cleans up.
set -u
IMAGE="${APP_IMAGE:-trading-ai-app:latest}"
NET=proxyrecovery-test
PROXY=proxyrecovery-caddy
APP=proxyrecovery-app
PORT=18091
DIR=$(mktemp -d /var/tmp/proxyrecovery.XXXXXX)
cleanup() {
  docker rm -f "$PROXY" "$APP" >/dev/null 2>&1
  docker network rm "$NET" >/dev/null 2>&1
  rm -rf "$DIR"
}
trap cleanup EXIT

# Same upstream block as deploy/Caddyfile, on plain HTTP for the test.
cat > "$DIR/Caddyfile" <<'EOF'
:8080 {
	reverse_proxy app:8000 {
		lb_try_duration 30s
		lb_try_interval 1s
		header_up X-Real-IP {remote_host}
	}
}
EOF

# Slow-starting backend: listens only after 15 s, like the app after a restart.
start_app() {
  docker run -d --name "$APP" --network "$NET" --network-alias app \
    --entrypoint sh "$IMAGE" -c "sleep 15; exec python -m http.server 8000 --directory /usr" >/dev/null
}

docker network create "$NET" >/dev/null || { echo "could not create test network"; exit 1; }
docker run -d --name "$PROXY" --network "$NET" -p "127.0.0.1:$PORT:8080" \
  -v "$DIR/Caddyfile:/etc/caddy/Caddyfile:ro" caddy:2 >/dev/null || { echo "could not start test proxy"; exit 1; }
sleep 4
P0=$(docker inspect -f '{{.State.StartedAt}}' "$PROXY")

# Phase 1: first start. ONE request is sent while the app is still starting. The proxy must hold it
# until the app listens and return 200. No client-side retry is allowed, so the test measures the proxy.
start_app
code=$(curl -s -o /dev/null -w '%{http_code}' -m 40 "http://127.0.0.1:$PORT/" || echo 000)
echo "first start, single request during app startup: HTTP $code"
[ "$code" = 200 ] || { echo "FAIL: proxy did not hold the request until the app was up"; exit 1; }

# Phase 2: recreate the app (new container, same alias) and send ONE request during its startup window.
docker rm -f "$APP" >/dev/null 2>&1
start_app
code=$(curl -s -o /dev/null -w '%{http_code}' -m 40 "http://127.0.0.1:$PORT/" || echo 000)
echo "after app recreation, single request during startup: HTTP $code (proxy not restarted)"
[ "$code" = 200 ] || { echo "FAIL: proxy did not recover after app recreation"; exit 1; }

# The proxy must still be the same container instance (no restart).
P1=$(docker inspect -f '{{.State.StartedAt}}' "$PROXY")
[ "$P0" = "$P1" ] || { echo "FAIL: proxy was restarted during the test"; exit 1; }
echo "PASS: proxy recovered from app startup and recreation without a restart"
exit 0
