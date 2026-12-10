-- Current definitions of the hash-chain triggers, re-applied after migrations on every run: app_schema.sql (run first,
-- every time) still contains the original audit_chain(), which picked the tip by highest id and could fork under
-- concurrency. Keep this file and the latest migration that changes these functions identical.
create or replace function audit_chain() returns trigger language plpgsql security definer set search_path = public as $$
begin
  perform pg_advisory_xact_lock(hashtext('audit:' || new.tenant_id));
  select coalesce((select hash from chain_tip where chain = 'audit' and tenant_id = new.tenant_id), repeat('0', 64))
    into new.prev_hash;
  new.hash := encode(sha256(convert_to(new.prev_hash || '|' || new.tenant_id || '|' || new.ts::text || '|' ||
              new.principal || '|' || new.action || '|' || new.args_hash || '|' || new.result_code, 'UTF8')), 'hex');
  insert into chain_tip values ('audit', new.tenant_id, new.hash)
    on conflict (chain, tenant_id) do update set hash = excluded.hash;
  return new;
end $$;

create or replace function case_event_chain() returns trigger language plpgsql security definer set search_path = public as $$
begin
  perform pg_advisory_xact_lock(hashtext('case_event:' || new.tenant_id));
  select coalesce((select hash from chain_tip where chain = 'case_event' and tenant_id = new.tenant_id), repeat('0', 64))
    into new.prev_hash;
  new.hash := encode(sha256(convert_to(new.prev_hash || '|' || new.tenant_id || '|' || new.case_id || '|' || new.ts::text
              || '|' || new.actor || '|' || new.action || '|' || coalesce(new.from_state, '') || '|' ||
              coalesce(new.to_state, '') || '|' || coalesce(new.reason, '') || '|' || new.data::text, 'UTF8')), 'hex');
  insert into chain_tip values ('case_event', new.tenant_id, new.hash)
    on conflict (chain, tenant_id) do update set hash = excluded.hash;
  return new;
end $$;
