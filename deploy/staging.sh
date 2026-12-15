#!/usr/bin/env bash
# Set up (first run) and redeploy the staging stack. Run from the staging copy of the code:
#   bash /root/alpr-backend-staging/deploy/staging.sh
# CI runs it after each push to the staging branch. Production must already be running from
# /root/alpr-backend (its Caddy serves staging on port 8443).
#
# First run only: writes deploy/.env with its own random Postgres password and admin key, and copies
# business.env.example to business.env (test prices). Later runs never change either file.
set -euo pipefail
cd "$(dirname "$0")"

PROD_DIR=${PROD_DIR:-/root/alpr-backend}

docker network inspect alpr-edge >/dev/null 2>&1 || docker network create alpr-edge >/dev/null

if [ ! -f .env ]; then
  domain=$(sed -n 's/^DOMAIN=//p' "$PROD_DIR/deploy/.env" 2>/dev/null || true)
  if [ -z "$domain" ]; then
    echo "Can't read DOMAIN from $PROD_DIR/deploy/.env. Set up production first (deploy/setup.sh)." >&2
    exit 1
  fi
  umask 077
  cat > .env <<ENV
COMPOSE_FILE=docker-compose.staging.yml
PUBLIC_URL=https://$domain:8443
POSTGRES_PASSWORD=$(openssl rand -hex 24)
ADMIN_API_KEY=$(openssl rand -hex 32)
ENV
  echo "Wrote staging deploy/.env (its own admin key: cat $(pwd)/.env)."
fi

if [ ! -f business.env ]; then
  cp business.env.example business.env
  echo "Copied business.env.example to staging business.env (test values; edit if you like)."
fi

if command -v ufw >/dev/null && ufw status | grep -q active; then
  ufw allow 8443 >/dev/null
fi

exec bash ./redeploy.sh
