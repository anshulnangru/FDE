#!/usr/bin/env bash
# Deploy the backend to the EC2 server: copy the code, copy .env.prod as the server's .env, rebuild and restart.
# Run from anywhere:  ./scripts/deploy.sh      (the UI deploys separately: `vercel deploy --prod` in ui/)
set -euo pipefail
cd "$(dirname "$0")/.."
HOST="${DEPLOY_HOST:-ubuntu@52.66.147.171}"

rsync -az --delete --exclude '.*/' --exclude tests --exclude ui --exclude docs --exclude backups --exclude '.env*' \
  --include 'data/' --include 'data/reference/***' --include 'data/policy/***' --include 'data/generated/' \
  --include 'data/generated/*/' --include 'data/generated/*.json' --include 'data/generated/*/*.json' \
  --include 'data/generated/*/*.yaml' --exclude 'data/**' ./ "$HOST:~/backend/"
ssh "$HOST" 'umask 077; cat > ~/backend/.env' < .env.prod
ssh "$HOST" 'cd ~/backend && docker compose -f compose.yaml -f compose.prod.yaml up -d --build'
