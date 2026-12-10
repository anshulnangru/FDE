-- 0002: cases, declared workflows, events (transactional outbox), corrections, waivers, approvals, payments,
-- tasks, forms, notifications, people (users + sessions), agent traces, customer tools, CRM, imports.
-- History is append-only: corrections, case events, approvals and form versions are never rewritten; an approval
-- that stops being valid is revoked (revoked_at set once) and a case event says why.

-- Machine tokens say what they are; only human sessions may sign off or release payment.
alter table api_token add column if not exists kind text not null default 'agent' check (kind in ('agent', 'service'));
alter table api_token drop constraint if exists api_token_role_check;
alter table api_token add constraint api_token_role_check check (role in ('agent', 'analyst', 'approver', 'auditor', 'service'));
create or replace function resolve_token(p_hash text)
returns table (tenant_id text, principal text, role text, scopes text[])
language sql stable security definer set search_path = public as $$
  select tenant_id, principal, role, scopes from api_token where token_hash = p_hash and not revoked
$$;

-- Credit notes and purchase orders are extracted too; only kind = 'invoice' rows take part in duplicate checks.
alter table invoice add column if not exists kind text not null default 'invoice'
  check (kind in ('invoice', 'credit_note', 'purchase_order'));

-- People. Passwords: scrypt (services/people.py), never stored in plain text.
create table if not exists app_user (
  tenant_id      text not null references tenant,
  user_id        text not null check (user_id ~ '^[a-z0-9][a-z0-9._-]{1,40}$'),
  display_name   text not null,
  role           text not null check (role in ('ap_clerk', 'auditor', 'payments', 'dept_staff', 'manager', 'admin')),
  department     text,
  password_hash  text not null,
  active         boolean not null default true,
  failed_logins  int not null default 0,
  locked_until   timestamptz,
  created_at     timestamptz not null default now(),
  created_by     text not null,
  primary key (tenant_id, user_id)
);

create table if not exists user_session (
  session_hash  text primary key check (session_hash ~ '^[0-9a-f]{64}$'),
  tenant_id     text not null,
  user_id       text not null,
  csrf_hash     text not null,
  created_at    timestamptz not null default now(),
  expires_at    timestamptz not null,
  revoked       boolean not null default false,
  foreign key (tenant_id, user_id) references app_user
);

create or replace function resolve_session(p_hash text)
returns table (tenant_id text, user_id text, role text, display_name text, department text, csrf_hash text)
language sql stable security definer set search_path = public as $$
  select s.tenant_id, s.user_id, u.role, u.display_name, u.department, s.csrf_hash
  from user_session s join app_user u using (tenant_id, user_id)
  where s.session_hash = p_hash and not s.revoked and s.expires_at > now() and u.active
$$;

-- Cases: one per received document. case_id is derived from the document hash, so creating it twice is a no-op.
create table if not exists case_file (
  tenant_id        text not null,
  case_id          text not null check (case_id ~ '^C-[0-9A-F]{10}$'),
  document_id      text not null,
  workflow         text not null,
  state            text not null,
  department       text,
  owner            text,                         -- user_id; null = the department queue
  priority         text not null default 'normal' check (priority in ('low', 'normal', 'high', 'critical')),
  due_at           timestamptz,
  title            text not null,
  class_confidence real not null,
  class_signals    text[] not null default '{}',
  supplier_id      text,
  amount           numeric(14, 2),
  currency         text,
  recommendation   text,                         -- latest verification: ready_to_pay | hold | reject (code decides)
  risk_flags       text[] not null default '{}',
  hold_reason      text,                         -- why a step could not finish (service down, data missing)
  version          int not null default 1,       -- optimistic concurrency: every change bumps it
  created_at       timestamptz not null default now(),
  updated_at       timestamptz not null default now(),
  primary key (tenant_id, case_id),
  unique (tenant_id, document_id),
  foreign key (tenant_id, document_id) references document
);
create index if not exists case_queue_idx on case_file (tenant_id, state, department, priority);

-- Every change to a case, hash-chained per tenant like audit_event (tamper-evident).
create table if not exists case_event (
  id          bigint generated always as identity primary key,
  tenant_id   text not null,
  case_id     text not null,
  ts          timestamptz not null default now(),
  actor       text not null,                     -- user_id, token principal, or 'system'
  actor_kind  text not null check (actor_kind in ('human', 'agent', 'service', 'system')),
  action      text not null,
  from_state  text,
  to_state    text,
  reason      text,
  data        jsonb not null default '{}',
  prev_hash   text not null,
  hash        text not null,
  foreign key (tenant_id, case_id) references case_file
);
create index if not exists case_event_case_idx on case_event (tenant_id, case_id, id);

create or replace function case_event_chain() returns trigger language plpgsql as $$
begin
  perform pg_advisory_xact_lock(hashtext('case_event:' || new.tenant_id));
  select coalesce((select hash from case_event where tenant_id = new.tenant_id order by id desc limit 1),
                  repeat('0', 64)) into new.prev_hash;
  new.hash := encode(sha256(convert_to(new.prev_hash || '|' || new.tenant_id || '|' || new.case_id || '|' || new.ts::text
              || '|' || new.actor || '|' || new.action || '|' || coalesce(new.from_state, '') || '|' ||
              coalesce(new.to_state, '') || '|' || coalesce(new.reason, '') || '|' || new.data::text, 'UTF8')), 'hex');
  return new;
end $$;
drop trigger if exists case_event_chain on case_event;
create trigger case_event_chain before insert on case_event for each row execute function case_event_chain();
drop trigger if exists case_event_immutable on case_event;
create trigger case_event_immutable before update or delete on case_event for each row execute function audit_immutable();

-- Human corrections of extracted fields: append-only; the effective value is the latest one.
create table if not exists correction (
  id          bigint generated always as identity primary key,
  tenant_id   text not null,
  case_id     text not null,
  field       text not null,
  old_value   jsonb,
  new_value   jsonb,
  actor       text not null,
  reason      text not null,
  ts          timestamptz not null default now(),
  foreign key (tenant_id, case_id) references case_file
);
drop trigger if exists correction_immutable on correction;
create trigger correction_immutable before update or delete on correction for each row execute function audit_immutable();

-- One row per verification run. inputs_hash covers effective fields, reference as_of dates and active waivers:
-- an approval is only valid for the inputs_hash it was given on.
create table if not exists check_run (
  tenant_id         text not null,
  case_id           text not null,
  run_no            int not null,
  trigger           text not null,
  inputs_hash       text not null,
  recommendation    text,                          -- ready_to_pay | hold | reject | null (not an invoice)
  findings          jsonb not null,                -- [{code, severity, message, evidence, waived}]
  checks_performed  text[] not null,
  checks_not_performed jsonb not null default '[]',
  risk              jsonb not null default '{}',   -- authenticity / duplicate risk signals
  ts                timestamptz not null default now(),
  primary key (tenant_id, case_id, run_no),
  foreign key (tenant_id, case_id) references case_file
);

-- A manager may waive a SOFT finding with a reason; the waiver is bound to that finding's evidence. Hard findings
-- (exact duplicate, sanctions hit) cannot be waived.
create table if not exists waiver (
  id            bigint generated always as identity primary key,
  tenant_id     text not null,
  case_id       text not null,
  code          text not null,
  evidence_hash text not null,
  actor         text not null,
  reason        text not null,
  ts            timestamptz not null default now(),
  revoked_at    timestamptz,
  revoked_reason text,
  foreign key (tenant_id, case_id) references case_file
);

create table if not exists approval (
  id            bigint generated always as identity primary key,
  tenant_id     text not null,
  case_id       text not null,
  kind          text not null check (kind in ('audit', 'po_approval', 'payment_release')),
  decision      text not null check (decision in ('approved', 'rejected', 'returned', 'released')),
  actor         text not null,
  reason        text,
  basis_hash    text not null,                    -- check_run.inputs_hash the decision was made on
  ts            timestamptz not null default now(),
  revoked_at    timestamptz,
  revoked_reason text,
  foreign key (tenant_id, case_id) references case_file
);
create index if not exists approval_case_idx on approval (tenant_id, case_id);

-- The payment queue. Nothing here moves money: a person releases the payment in the payment system and records it.
create table if not exists payment (
  tenant_id      text not null,
  payment_id     text not null,
  case_id        text not null,
  kind           text not null check (kind in ('invoice', 'credit')),
  supplier_id    text,
  supplier_name  text,
  invoice_number text not null,
  amount         numeric(14, 2) not null,
  currency       text not null,
  due_date       date,
  bank_masked    text,
  status         text not null check (status in ('queued', 'released', 'rejected', 'cancelled')),
  audited        boolean not null,
  approval_id    bigint not null,
  queued_at      timestamptz not null default now(),
  decided_by     text,
  decided_at     timestamptz,
  reason         text,
  primary key (tenant_id, payment_id),
  foreign key (tenant_id, case_id) references case_file
);
-- Database-level guard against paying twice: one live payment per case, and per supplier + invoice number.
create unique index if not exists payment_one_live_per_case on payment (tenant_id, case_id) where status in ('queued', 'released');
create unique index if not exists payment_one_live_per_invoice on payment (tenant_id, coalesce(supplier_id, supplier_name), invoice_number, kind)
  where status in ('queued', 'released');

create table if not exists task (
  tenant_id    text not null,
  task_id      bigint generated always as identity,
  case_id      text not null,
  kind         text not null,
  department   text not null,
  assignee     text,
  title        text not null,
  status       text not null default 'open' check (status in ('open', 'done', 'cancelled')),
  priority     text not null default 'normal',
  due_at       timestamptz,
  created_at   timestamptz not null default now(),
  done_at      timestamptz,
  done_by      text,
  note         text,
  primary key (tenant_id, task_id),
  foreign key (tenant_id, case_id) references case_file
);
create index if not exists task_queue_idx on task (tenant_id, status, department);

-- Company forms filled from the documents. Each save is a new version; fields carry value, source and confidence.
create table if not exists form (
  tenant_id   text not null,
  case_id     text not null,
  form_type   text not null,
  version     int not null,
  fields      jsonb not null,
  status      text not null check (status in ('needs_review', 'complete', 'confirmed')),
  actor       text not null,
  ts          timestamptz not null default now(),
  primary key (tenant_id, case_id, form_type, version),
  foreign key (tenant_id, case_id) references case_file
);

create table if not exists notification (
  tenant_id   text not null,
  id          bigint generated always as identity,
  recipient   text not null,                      -- 'role:<role>' or 'user:<user_id>'
  case_id     text,
  message     text not null,
  ts          timestamptz not null default now(),
  read_at     timestamptz,
  primary key (tenant_id, id)
);
create index if not exists notification_recipient_idx on notification (tenant_id, recipient, read_at);

-- Transactional outbox: written in the same transaction as the change that caused it. A worker claims events
-- (skip locked), runs the handler and marks the event done in the handler's transaction: each step runs once.
create table if not exists event (
  id           bigint generated always as identity primary key,
  tenant_id    text not null,
  type         text not null,
  case_id      text,
  idem_key     text not null,
  payload      jsonb not null default '{}',
  status       text not null default 'pending' check (status in ('pending', 'running', 'done', 'dead')),
  attempts     int not null default 0,
  available_at timestamptz not null default now(),
  locked_until timestamptz,
  last_error   text,
  created_at   timestamptz not null default now(),
  processed_at timestamptz,
  unique (tenant_id, idem_key)
);
create index if not exists event_pending_idx on event (available_at) where status in ('pending', 'running');

-- The worker serves every tenant but runs each handler inside that tenant's RLS transaction. Claiming is the one
-- cross-tenant step, so it is this narrow function rather than a broader grant.
create or replace function claim_events(p_limit int, p_lease_s int)
returns table (id bigint, tenant_id text)
language sql volatile security definer set search_path = public as $$
  update event e set status = 'running', attempts = e.attempts + 1,
                     locked_until = now() + make_interval(secs => p_lease_s)
  where e.id in (select x.id from event x
                 where x.available_at <= now()
                   and (x.status = 'pending' or (x.status = 'running' and x.locked_until < now()))
                 order by x.id for update skip locked limit p_limit)
  returning e.id, e.tenant_id
$$;

-- Agent runs: every step (tool call, model call) with inputs hash, output, timing and cost. Resumable by run_id.
create table if not exists agent_run (
  tenant_id   text not null,
  run_id      text not null,
  case_id     text,
  agent       text not null,
  status      text not null check (status in ('running', 'done', 'failed', 'stopped')),
  steps       jsonb not null default '[]',
  provider    text,
  tokens_in   int not null default 0,
  tokens_out  int not null default 0,
  cost_usd    numeric(10, 4) not null default 0,
  error       text,
  started_at  timestamptz not null default now(),
  finished_at timestamptz,
  primary key (tenant_id, run_id)
);
create index if not exists agent_run_case_idx on agent_run (tenant_id, case_id);

-- Customer tools ("add your tool"). Secrets are encrypted with APP_SECRET_KEY and only ever sent to the tool's own host.
create table if not exists connector (
  tenant_id     text not null,
  connector_id  text not null check (connector_id ~ '^[a-z0-9][a-z0-9_-]{1,40}$'),
  name          text not null,
  kind          text not null check (kind in ('mcp', 'http')),
  base_url      text not null,
  secret_enc    text,
  tools         jsonb not null default '[]',      -- discovered tools [{name, description, input_schema, read_only}]
  allowed_tools text[] not null default '{}',
  mapping       jsonb not null default '{}',      -- tool -> {arg: case field}
  access        text not null default 'read' check (access in ('read', 'write')),
  steps         jsonb not null default '[]',      -- [{workflow, after_state, tool, required}]
  enabled       boolean not null default false,
  timeout_s     real not null default 10,
  last_test     jsonb,
  created_by    text not null,
  created_at    timestamptz not null default now(),
  updated_at    timestamptz not null default now(),
  primary key (tenant_id, connector_id)
);

create table if not exists connector_call (
  tenant_id     text not null,
  id            bigint generated always as identity,
  connector_id  text not null,
  case_id       text,
  tool          text not null,
  args_hash     text not null,
  status        text not null check (status in ('ok', 'error', 'timeout', 'blocked', 'pending_approval', 'approved', 'refused')),
  result        jsonb,
  error         text,
  latency_ms    int,
  requested_by  text not null,
  approved_by   text,
  ts            timestamptz not null default now(),
  primary key (tenant_id, id)
);

-- CRM: built-in records (suppliers live in `supplier`), plus links to external systems for idempotent sync.
create table if not exists contact (
  tenant_id    text not null,
  contact_id   text not null,
  supplier_id  text,
  name         text not null,
  email        text,
  phone        text,
  title        text,
  updated_at   timestamptz not null default now(),
  updated_by   text not null,
  primary key (tenant_id, contact_id)
);

create table if not exists crm_link (
  tenant_id    text not null,
  system       text not null,
  entity       text not null,
  local_id     text not null,
  external_id  text not null,
  synced_hash  text not null,
  synced_at    timestamptz not null default now(),
  primary key (tenant_id, system, entity, local_id)
);

create table if not exists import_batch (
  tenant_id    text not null,
  batch_id     text not null,
  entity       text not null,
  filename     text not null,
  rows         jsonb not null,                    -- [{row, data, status: new|same|conflict|invalid, errors, current}]
  status       text not null check (status in ('preview', 'committed', 'cancelled')),
  created_by   text not null,
  created_at   timestamptz not null default now(),
  committed_by text,
  committed_at timestamptz,
  primary key (tenant_id, batch_id)
);

-- Supplier master edits (CRM, imports) are versioned too.
create table if not exists supplier_change (
  id           bigint generated always as identity primary key,
  tenant_id    text not null,
  supplier_id  text not null,
  before       jsonb,
  after        jsonb not null,
  actor        text not null,
  source       text not null,
  ts           timestamptz not null default now()
);

-- Row-level security on every new tenant table.
do $$
declare t text;
begin
  foreach t in array array['app_user','user_session','case_file','case_event','correction','check_run','waiver','approval',
                           'payment','task','form','notification','event','agent_run','connector','connector_call',
                           'contact','crm_link','import_batch','supplier_change'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
    execute format('drop policy if exists tenant_isolation on %I', t);
    execute format($p$create policy tenant_isolation on %I using (tenant_id = (select current_setting('app.tenant', true)))
                      with check (tenant_id = (select current_setting('app.tenant', true)))$p$, t);
  end loop;
end $$;

-- Grants: insert-only for history, update only where a row has a lifecycle.
grant select, insert on case_event, correction, check_run, form, agent_run, connector_call, supplier_change to assurance_app;
grant select, insert, update on case_file, waiver, approval, payment, task, notification, event, agent_run, connector,
  contact, crm_link, import_batch, app_user, user_session, connector_call to assurance_app;
grant update on supplier to assurance_app;
grant insert on supplier to assurance_app;
grant delete on connector to assurance_app;   -- removing a customer tool; its call history stays
revoke all on function resolve_session(text) from public;
grant execute on function resolve_session(text) to assurance_app;
revoke all on function claim_events(int, int) from public;
grant execute on function claim_events(int, int) to assurance_app;
