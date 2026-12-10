#!/usr/bin/env bash
# One command from a clean checkout: creates .env with strong random secrets if missing, then starts everything.
#   ./scripts/start.sh            (then open http://127.0.0.1:8000)
set -euo pipefail
cd "$(dirname "$0")/.."
rand() { python3 -c "import secrets,sys; print(secrets.token_urlsafe(int(sys.argv[1])))" "$1"; }
if [ ! -f .env ]; then
  cp .env.example .env
  chmod 600 .env
  sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(rand 24)|; s|^APP_DB_PASSWORD=.*|APP_DB_PASSWORD=$(rand 24)|" .env
  echo "Created .env with new database passwords."
fi
grep -q '^APP_SECRET_KEY=' .env || echo "APP_SECRET_KEY=$(python3 -c 'import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())')" >> .env
if ! grep -q '^DEMO_PASSWORD=' .env; then
  echo "DEMO_PASSWORD=Demo-$(rand 9)-2026" >> .env
fi
grep -q '^CRM_STANDIN_TOKEN=' .env || echo "CRM_STANDIN_TOKEN=$(rand 24)" >> .env
export APP_UID="$(id -u)" APP_GID="$(id -g)"
COMPOSE_PROFILES=localdb docker compose up --build -d
echo
echo "Starting. Open http://127.0.0.1:${API_PORT:-8000}  (company: wwi or nwt)"
echo "Demo users: clerk, auditor, payments, manager, admin, admin2, warehouse, procurement, safety, finops"
echo "Demo password: $(grep '^DEMO_PASSWORD=' .env | cut -d= -f2-)"
