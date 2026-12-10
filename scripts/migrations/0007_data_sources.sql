-- A company's own systems (Odoo, Zoho Books) that we read master data from. Read-only: nothing is written back.
-- A sync never changes records directly: it creates an import preview (import_batch) that an administrator reviews
-- and commits, exactly like an uploaded Excel file. The credential is encrypted with APP_SECRET_KEY (never returned).
create table if not exists data_source (
  tenant_id   text not null,
  source_id   text not null check (source_id ~ '^[a-z0-9][a-z0-9_-]{1,40}$'),
  kind        text not null check (kind in ('odoo', 'zoho_books')),
  name        text not null,
  base_url    text not null,
  config      jsonb not null default '{}',      -- odoo: {database, username}; zoho_books: {organization_id, region}
  secret_enc  text,
  enabled     boolean not null default true,
  last_sync   jsonb,                            -- {at, ok, batches|error}
  created_by  text not null,
  created_at  timestamptz not null default now(),
  updated_at  timestamptz not null default now(),
  primary key (tenant_id, source_id)
);

do $$
begin
  execute 'alter table data_source enable row level security';
  execute 'alter table data_source force row level security';
  execute 'drop policy if exists tenant_isolation on data_source';
  execute $p$create policy tenant_isolation on data_source using (tenant_id = (select current_setting('app.tenant', true)))
             with check (tenant_id = (select current_setting('app.tenant', true)))$p$;
end $$;
