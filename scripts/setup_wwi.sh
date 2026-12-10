#!/usr/bin/env bash
# Download the WWI backup (resumable), verify it, then restore it into the mssql container.
set -euo pipefail
cd "$(dirname "$0")/.."

URL=https://github.com/microsoft/sql-server-samples/releases/download/wide-world-importers-v1.0/WideWorldImporters-Full.bak
FILE=data/source/wwi/WideWorldImporters-Full.bak
SIZE=127111168   # from the GitHub release asset
SHA256=e842bad6ce02f74f166947e559dab1b476edd7eaae3da2ab9e3f522f1dd87124

mkdir -p "$(dirname "$FILE")"
[ "$(stat -c %s "$FILE" 2>/dev/null || echo 0)" = "$SIZE" ] || curl -fL -C - --retry 5 -o "$FILE" "$URL"
[ "$(stat -c %s "$FILE")" = "$SIZE" ] || { echo "size mismatch: $FILE" >&2; exit 1; }
echo "$SHA256  $FILE" | sha256sum -c -

docker compose up -d --wait mssql
docker compose run --rm wwi-restore
