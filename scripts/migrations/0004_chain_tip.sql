-- 0004: the hash chains took "the row with the highest id" as their tip. Ids are assigned before the trigger takes its
-- lock, so two concurrent inserts could both link to the same row (a fork). The tip now lives in a table that is read
-- and written under the same per-tenant lock. Existing rows are not rewritten; a fork made before this fix stays
-- visible to the verifier.
create table if not exists chain_tip (
  chain     text not null check (chain in ('audit', 'case_event')),
  tenant_id text not null,
  hash      text not null,
  primary key (chain, tenant_id)
);
insert into chain_tip (chain, tenant_id, hash)
  select distinct on (tenant_id) 'audit', tenant_id, hash from audit_event order by tenant_id, id desc
  on conflict do nothing;
insert into chain_tip (chain, tenant_id, hash)
  select distinct on (tenant_id) 'case_event', tenant_id, hash from case_event order by tenant_id, id desc
  on conflict do nothing;
revoke all on chain_tip from public;   -- written only by the security-definer triggers below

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
