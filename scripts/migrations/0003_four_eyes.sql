-- 0003: four-eyes controls found by the adversarial review.
-- 1. Approvals and payments cannot be rewritten: only revocation (once) and the queued -> decided step are allowed.
create or replace function approval_guard() returns trigger language plpgsql as $$
begin
  if old.revoked_at is not null
     or (new.id, new.tenant_id, new.case_id, new.kind, new.decision, new.actor, coalesce(new.reason, ''), new.basis_hash, new.ts)
        is distinct from (old.id, old.tenant_id, old.case_id, old.kind, old.decision, old.actor, coalesce(old.reason, ''), old.basis_hash, old.ts)
  then raise exception 'approval rows are write-once; only revocation is allowed';
  end if;
  return new;
end $$;
drop trigger if exists approval_guard on approval;
create trigger approval_guard before update on approval for each row execute function approval_guard();
create or replace function approval_nodelete() returns trigger language plpgsql as $$
begin raise exception 'approval rows cannot be deleted'; end $$;
drop trigger if exists approval_nodelete on approval;
create trigger approval_nodelete before delete on approval for each row execute function approval_nodelete();

create or replace function payment_guard() returns trigger language plpgsql as $$
begin
  if old.status <> 'queued' or new.status = 'queued'
     or (new.tenant_id, new.payment_id, new.case_id, new.kind, new.supplier_id, new.supplier_name, new.invoice_number, new.amount,
         new.currency, new.due_date, new.bank_masked, new.audited, new.approval_id, new.queued_at)
        is distinct from (old.tenant_id, old.payment_id, old.case_id, old.kind, old.supplier_id, old.supplier_name, old.invoice_number,
         old.amount, old.currency, old.due_date, old.bank_masked, old.audited, old.approval_id, old.queued_at)
  then raise exception 'payments are write-once: a queued payment can only be released, rejected or cancelled';
  end if;
  return new;
end $$;
drop trigger if exists payment_guard on payment;
create trigger payment_guard before update on payment for each row execute function payment_guard();
drop trigger if exists payment_nodelete on payment;
create trigger payment_nodelete before delete on payment for each row execute function approval_nodelete();

-- 2. Supplier master changes that move money (bank details, new or onboarded suppliers) wait for a second person.
alter table supplier_change add column if not exists status text not null default 'applied'
  check (status in ('pending', 'applied', 'refused'));
alter table supplier_change add column if not exists decided_by text;
alter table supplier_change add column if not exists decided_at timestamptz;
grant update (status, decided_by, decided_at) on supplier_change to assurance_app;

-- 3. Privileged user changes (granting auditor/payments/manager/admin, resetting someone else's password) need a
--    second administrator. Only the password hash is kept, never the password.
create table if not exists admin_request (
  id           bigint generated always as identity primary key,
  tenant_id    text not null,
  kind         text not null check (kind in ('create_user', 'update_user')),
  target       text not null,
  payload      jsonb not null,
  requested_by text not null,
  status       text not null default 'pending' check (status in ('pending', 'applied', 'refused')),
  decided_by   text,
  decided_at   timestamptz,
  ts           timestamptz not null default now()
);
alter table admin_request enable row level security;
alter table admin_request force row level security;
drop policy if exists tenant_isolation on admin_request;
create policy tenant_isolation on admin_request using (tenant_id = (select current_setting('app.tenant', true)))
  with check (tenant_id = (select current_setting('app.tenant', true)));
grant select, insert, update on admin_request to assurance_app;
