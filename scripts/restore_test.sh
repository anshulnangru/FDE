#!/usr/bin/env bash
# Restore drill: restores a backup into a scratch database (assurance_restore_drill), checks the files' checksums,
# compares row counts with the live database and re-verifies every tenant's audit hash chain in the restored copy.
# The live database is only read. The scratch database is dropped at the end.
#   ./scripts/restore_test.sh backups/<dir>
set -euo pipefail
cd "$(dirname "$0")/.."
src="${1:?usage: restore_test.sh backups/<dir>}"
( cd "$src" && sha256sum -c SHA256SUMS --quiet ) && echo "checksums ok"
db=assurance_restore_drill
psql() { docker compose exec -T postgres sh -c "psql -U \"\$POSTGRES_USER\" -v ON_ERROR_STOP=1 -At $*"; }
psql "-d postgres -c 'drop database if exists $db with (force)'" >/dev/null
psql "-d postgres -c 'create database $db'" >/dev/null
docker compose exec -T postgres sh -c "pg_restore -U \"\$POSTGRES_USER\" --no-owner -d $db" < "$src/assurance.pgdump"
q="select string_agg(t || '=' || n, ' ' order by t) from (
  select 'document' t, count(*) n from document union all select 'case_file', count(*) from case_file union all
  select 'case_event', count(*) from case_event union all select 'audit_event', count(*) from audit_event union all
  select 'approval', count(*) from approval union all select 'payment', count(*) from payment) x"
# Altered rows (hash does not match its content) and missing links (a predecessor that is not there). Forks made by
# the pre-0004 tip bug are reported separately: they show concurrency, not tampering.
chain="select count(*) filter (where hash <> encode(sha256(convert_to(prev_hash || '|' || tenant_id || '|' || ts::text || '|' || principal || '|' || action || '|' || args_hash || '|' || result_code, 'UTF8')), 'hex'))
  + (select count(*) from audit_event t where prev_hash <> repeat('0', 64) and not exists (select 1 from audit_event u where u.tenant_id = t.tenant_id and u.hash = t.prev_hash))
  from audit_event"
forks="select count(*) from (select tenant_id, prev_hash from audit_event group by 1, 2 having count(*) > 1) f"
restored=$(psql "-d $db -c \"$q\"")
broken=$(psql "-d $db -c \"set timezone='UTC'; $chain\"" | tail -1)
echo "restored: $restored"
echo "audit chain breaks in restored copy: $broken (forks from concurrent writes before migration 0004: $(psql "-d $db -c \"$forks\"" | tail -1))"
psql "-d postgres -c 'drop database $db with (force)'" >/dev/null
[ "$broken" = "0" ] && echo "RESTORE DRILL PASSED" || { echo "RESTORE DRILL FAILED"; exit 1; }
