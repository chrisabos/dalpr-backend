#!/usr/bin/env bash
# Rebuild and restart the stack after new code lands in this folder, then wait for /health.
# CI runs it on the Linode after each merge to main (and, through staging.sh, after each push to staging);
# you can also run it by hand:   bash deploy/redeploy.sh
# It never creates or changes deploy/.env or deploy/business.env (those stay on the server only).
# Which stack it runs comes from deploy/.env: the staging copy sets COMPOSE_FILE and PUBLIC_URL there.
set -euo pipefail
cd "$(dirname "$0")"

for f in .env business.env; do
  if [ ! -f "$f" ]; then
    echo "deploy/$f is missing on this server. Run deploy/setup.sh first (see README)." >&2
    exit 1
  fi
done

# Shared network that lets production's Caddy reach the staging API (port 8443).
docker network inspect alpr-edge >/dev/null 2>&1 || docker network create alpr-edge >/dev/null

docker compose up -d --build --remove-orphans

# Caddy reads its bind-mounted Caddyfile only when it starts, and rsync replaces the file rather than
# editing it, so restart Caddy (production stack only) when the copy it runs differs from this folder's.
if docker compose ps --services | grep -qx caddy; then
  if ! docker compose exec -T caddy cat /etc/caddy/Caddyfile 2>/dev/null | cmp -s - Caddyfile; then
    echo "Caddyfile changed: restarting Caddy"
    docker compose restart caddy
  fi
fi
docker image prune -f >/dev/null

. ./.env
url=${PUBLIC_URL:-https://$DOMAIN}
echo "Waiting for $url/health ..."
# Production must answer as production: a staging answer means Caddy is proxying to the wrong stack.
want='"staging":false'
[ -n "${PUBLIC_URL:-}" ] && want='"staging":true'
for i in $(seq 1 36); do
  if body=$(curl -fsS "$url/health" 2>/dev/null); then
    if printf '%s' "$body" | tr -d ' ' | grep -q "$want"; then
      echo "Live: $url"
      exit 0
    fi
    echo "  $url/health answered $body (expected $want)"
  fi
  sleep 5
done
echo "Not healthy after 3 minutes. Recent logs:" >&2
docker compose logs --tail 80 >&2
exit 1
