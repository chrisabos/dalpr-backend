#!/usr/bin/env bash
# Rebuild and restart the stack after new code lands in this folder, then wait for /health.
# CI runs it on the Linode after each merge to main; you can also run it by hand:
#   bash deploy/redeploy.sh
# It never creates or changes deploy/.env or deploy/business.env (those stay on the server only).
set -euo pipefail
cd "$(dirname "$0")"

for f in .env business.env; do
  if [ ! -f "$f" ]; then
    echo "deploy/$f is missing on this server. Run deploy/setup.sh first (see README)." >&2
    exit 1
  fi
done

docker compose up -d --build --remove-orphans
docker image prune -f >/dev/null

. ./.env
echo "Waiting for https://$DOMAIN/health ..."
for i in $(seq 1 36); do
  if curl -fsS "https://$DOMAIN/health" >/dev/null 2>&1; then
    echo "Live: https://$DOMAIN"
    exit 0
  fi
  sleep 5
done
echo "Not healthy after 3 minutes. Recent logs:" >&2
docker compose logs --tail 80 api caddy >&2
exit 1
