-- App database schema. Idempotent: safe to re-run.
-- Owner = the compose admin user. The API and MCP server connect as assurance_app, which is not the owner,
-- has no BYPASSRLS, and therefore only ever sees rows of the tenant set by `SET LOCAL app.tenant`.

create extension if not exists vector;

-- Earlier (M3/M4) document tables had a mailbox shape. Keep their rows, renamed, instead of dropping them.
do $$
begin
  if exists (select 1 from information_schema.columns where table_name = 'document' and column_name = 'channel') then
    alter table invoice rename to legacy_m4_invoice;
    alter table document rename to legacy_m4_document;
    alter table contract_page rename to legacy_m4_contract_page;
    alter index if exists document_pkey rename to legacy_m4_document_pkey;
    alter index if exists document_received_idx rename to legacy_m4_document_received_idx;
    alter index if exists invoice_pkey rename to legacy_m4_invoice_pkey;
    alter index if exists invoice_supplier_idx rename to legacy_m4_invoice_supplier_idx;
    alter index if exists contract_page_pkey rename to legacy_m4_contract_page_pkey;
    alter index if exists contract_page_tsv_idx rename to legacy_m4_contract_page_tsv_idx;
  end if;
  -- legacy rows are kept as they were, but must not pin current reference data
  if to_regclass('legacy_m4_contract_page') is not null then
    alter table legacy_m4_contract_page drop constraint if exists contract_page_tenant_id_contract_id_fkey;
  end if;
end $$;

create table if not exists tenant (
  tenant_id   text primary key,
  name        text not null,
  config      jsonb not null default '{}'
);

-- Token hashes only (sha256 hex); the plaintext token is shown once at creation and never stored.
create table if not exists api_token (
  token_hash  text primary key check (token_hash ~ '^[0-9a-f]{64}$'),
  tenant_id   text not null references tenant,
  principal   text not null,
  role        text not null check (role in ('agent', 'analyst', 'approver', 'auditor')),
  scopes      text[] not null,
  revoked     boolean not null default false
);

-- Reference data (vendor master, contract register): loaded per tenant from files, replaced on reload.
create table if not exists supplier (
  tenant_id       text not null references tenant,
  supplier_id     text not null,
  erp_supplier_id int,
  name            text not null,
  onboarded       boolean not null,          -- false = seen on documents but not in the vendor master
  profile         jsonb not null,            -- bank, payment_days, po_required, tax_rate, flags, address
  primary key (tenant_id, supplier_id)
);

create table if not exists contract (
  tenant_id    text not null,
  contract_id  text not null,
  supplier_id  text not null,
  terms        jsonb not null,               -- shortcut: prices kept as jsonb, normalise to contract_price if querying by item
  primary key (tenant_id, contract_id),
  foreign key (tenant_id, supplier_id) references supplier
);
create index if not exists contract_supplier_idx on contract (tenant_id, supplier_id);

-- Which reference sources a tenant has, from which file and as of when (shown with every check that uses them).
create table if not exists reference_load (
  tenant_id   text not null references tenant,
  source      text not null,
  path        text not null,
  sha256      text not null check (sha256 ~ '^[0-9a-f]{64}$'),
  entries     int not null,
  as_of       text,
  loaded_at   timestamptz not null default now(),
  primary key (tenant_id, source)
);

-- Ingested documents. One row per distinct file per tenant (dedupe by content hash); never deleted by ingestion.
create table if not exists document (
  tenant_id       text not null references tenant,
  document_id     text not null check (document_id ~ '^[A-Za-z0-9_.:-]{1,64}$'),
  sha256          text not null check (sha256 ~ '^[0-9a-f]{64}$'),
  filename        text not null,
  mime            text not null,
  size_bytes      int not null,
  stored_path     text not null,               -- relative to Settings.store_root
  source          text not null check (source in ('api', 'mcp', 'sample')),
  ingested_by     text not null,
  received_at     timestamptz not null,
  ingested_at     timestamptz not null default now(),
  pipeline        text not null,               -- parser + classifier + extractor versions
  schema_version  text not null,
  page_count      int not null,
  ocr_pages       int[] not null,
  doc_type        text not null,
  doc_type_confidence real not null,
  doc_type_signals text[] not null,
  supplier_id     text,                        -- invoices: from the extracted supplier name; contracts: from the register
  contract_id     text,
  parsed          jsonb not null,              -- the normalised document (ingest/schema.py, document/v1)
  primary key (tenant_id, document_id),
  unique (tenant_id, sha256)
);
create index if not exists document_received_idx on document (tenant_id, received_at);

-- Retrieval passages: one page each at most, so every hit cites file + page.
create table if not exists chunk (
  tenant_id    text not null,
  document_id  text not null,
  chunk_no     int not null,
  page         int not null,
  text         text not null,
  tsv          tsvector generated always as (to_tsvector('english', text)) stored,
  primary key (tenant_id, document_id, chunk_no),
  foreign key (tenant_id, document_id) references document
);
create index if not exists chunk_tsv_idx on chunk using gin (tsv);

create table if not exists invoice (
  tenant_id       text not null,
  invoice_id      text not null,               -- = document_id
  supplier_id     text,
  fields          jsonb not null,              -- canonical Invoice (core/models.py), confident fields only
  extractor       text not null,
  extraction      jsonb not null,              -- every field with value, page, bbox, confidence
  missing_fields  text[] not null,             -- required fields the checks could not use (held as MISSING_DATA)
  primary key (tenant_id, invoice_id),
  foreign key (tenant_id, invoice_id) references document
);
create index if not exists invoice_supplier_idx on invoice (tenant_id, supplier_id);

-- Sanctions reference data: public lists shared by all tenants (no RLS), reloaded when the source file's hash changes.
create table if not exists sanctions_list (
  list       text primary key,
  sha256     text not null check (sha256 ~ '^[0-9a-f]{64}$'),
  entries    int not null,
  loaded_at  timestamptz not null default now()
);
alter table sanctions_list add column if not exists as_of text;
create table if not exists sanctions_entity (
  list  text not null references sanctions_list on delete cascade,
  name  text not null,
  primary key (list, name)
);

-- Append-only, hash-chained per tenant: hash = sha256(prev_hash || canonical row).
create table if not exists audit_event (
  id          bigint generated always as identity primary key,
  tenant_id   text not null,
  ts          timestamptz not null default now(),
  principal   text not null,
  action      text not null,
  args_hash   text not null,
  result_code text not null,
  latency_ms  int not null,
  prev_hash   text not null,
  hash        text not null
);
create index if not exists audit_tenant_idx on audit_event (tenant_id, id);

create or replace function audit_chain() returns trigger language plpgsql as $$
begin
  perform pg_advisory_xact_lock(hashtext('audit:' || new.tenant_id));   -- serialise per tenant
  select coalesce((select hash from audit_event where tenant_id = new.tenant_id order by id desc limit 1),
                  repeat('0', 64)) into new.prev_hash;
  new.hash := encode(sha256(convert_to(new.prev_hash || '|' || new.tenant_id || '|' || new.ts::text || '|' ||
              new.principal || '|' || new.action || '|' || new.args_hash || '|' || new.result_code, 'UTF8')), 'hex');
  return new;
end $$;
create or replace function audit_immutable() returns trigger language plpgsql as $$
begin raise exception 'audit_event is append-only'; end $$;
drop trigger if exists audit_chain on audit_event;
create trigger audit_chain before insert on audit_event for each row execute function audit_chain();
drop trigger if exists audit_immutable on audit_event;
create trigger audit_immutable before update or delete on audit_event for each row execute function audit_immutable();

-- Row-level security: every tenant table, forced, keyed on the per-transaction setting.
-- current_setting(..., true) is NULL when unset, so a forgotten SET LOCAL returns no rows (fail closed).
do $$
declare t text;
begin
  foreach t in array array['tenant','supplier','contract','reference_load','document','chunk','invoice','audit_event'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
    execute format('drop policy if exists tenant_isolation on %I', t);
    execute format($p$create policy tenant_isolation on %I using (tenant_id = (select current_setting('app.tenant', true)))
                      with check (tenant_id = (select current_setting('app.tenant', true)))$p$, t);
  end loop;
end $$;

-- Token lookup happens before the tenant is known, so the app role may not read api_token directly:
-- it gets one narrow security-definer function instead.
create or replace function resolve_token(p_hash text)
returns table (tenant_id text, principal text, role text, scopes text[])
language sql stable security definer set search_path = public as $$
  select tenant_id, principal, role, scopes from api_token where token_hash = p_hash and not revoked
$$;

-- Least-privilege app role (password set by the loader from APP_DB_PASSWORD).
do $$ begin
  if not exists (select from pg_roles where rolname = 'assurance_app') then
    create role assurance_app login nobypassrls;
  end if;
end $$;
revoke all on all tables in schema public from assurance_app;
grant usage on schema public to assurance_app;
grant select on sanctions_list, sanctions_entity to assurance_app;
grant select on tenant, supplier, contract, reference_load, document, chunk, invoice, audit_event to assurance_app;
grant insert on document, chunk, invoice to assurance_app;   -- ingestion: insert only, never update or delete
grant insert on audit_event to assurance_app;
revoke all on function resolve_token(text) from public;
grant execute on function resolve_token(text) to assurance_app;
