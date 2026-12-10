#!/usr/bin/env bash
# Backup: database (pg_dump custom format) + original files (data/store) + a sha256 manifest.
#   ./scripts/backup.sh                 -> backups/<UTC timestamp>/
# Backups are never deleted by this script. Restore drill: ./scripts/restore_test.sh backups/<dir>
set -euo pipefail
cd "$(dirname "$0")/.."
dest="backups/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$dest"
chmod 700 "$dest"
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > "$dest/assurance.pgdump"
tar -czf "$dest/store.tgz" -C data store 2>/dev/null || tar -czf "$dest/store.tgz" --files-from /dev/null
( cd "$dest" && sha256sum assurance.pgdump store.tgz > SHA256SUMS )
echo "{\"created_at\": \"$(date -u +%FT%TZ)\", \"git_head\": \"$(git rev-parse HEAD 2>/dev/null || echo none)\"}" > "$dest/meta.json"
echo "$dest"
