#!/usr/bin/env bash
# One-time setup on a fresh Ubuntu 24.04 / Debian 12 Linode. Run as root from the
# alpr-backend folder:   sudo bash deploy/setup.sh [your.domain.com]
# With no domain it uses the Linode's built-in name, <ip-with-dashes>.ip.linodeusercontent.com.
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v docker >/dev/null; then
  curl -fsSL https://get.docker.com | sh
fi

# Firewall: SSH + web only. (Docker publishes 80/443 itself; Postgres is never published.)
if command -v ufw >/dev/null; then
  ufw allow OpenSSH >/dev/null; ufw allow 80/tcp >/dev/null; ufw allow 443 >/dev/null; ufw allow 8443/tcp >/dev/null; ufw --force enable >/dev/null
fi

if [ ! -f .env ]; then
  ip=$(curl -fsS4 https://ifconfig.me || hostname -I | awk '{print $1}')
  domain=${1:-"${ip//./-}.ip.linodeusercontent.com"}
  umask 077
  cat > .env <<ENV
DOMAIN=$domain
POSTGRES_PASSWORD=$(openssl rand -hex 24)
ADMIN_API_KEY=$(openssl rand -hex 32)
ENV
  echo "Wrote deploy/.env (keep it secret; it holds the admin key)."
fi

if [ ! -f business.env ]; then
  echo "deploy/business.env is missing: copy business.env.example to business.env and set your real prices,"
  echo "fees and limits first. They're kept on this server only, not in the repository."
  exit 1
fi

docker network inspect alpr-edge >/dev/null 2>&1 || docker network create alpr-edge >/dev/null
docker compose up -d --build

# Nightly database backup at 03:15, 7 days kept. Backups hold sightings too, so keeping them
# short keeps the 21-day retention promise roughly true (worst case 28 days).
mkdir -p /var/backups/alpr && chmod 700 /var/backups/alpr
cat > /etc/cron.d/alpr-backup <<CRON
15 3 * * * root cd $(pwd) && docker compose exec -T db pg_dump -U alpr -Fc alpr > /var/backups/alpr/alpr-\$(date +\%F).dump && find /var/backups/alpr -name '*.dump' -mtime +7 -delete
CRON

. ./.env
echo "Waiting for https://$DOMAIN/health ..."
for i in $(seq 1 60); do
  if curl -fsS "https://$DOMAIN/health" >/dev/null 2>&1; then
    echo "Live: https://$DOMAIN   (API docs: https://$DOMAIN/docs)"
    exit 0
  fi
  sleep 5
done
echo "Not answering yet. Check: docker compose logs caddy api"
exit 1
