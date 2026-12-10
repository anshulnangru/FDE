-- Privileges of the least-privilege app role on tables created by migrations. Re-applied after every migration run,
-- because app_schema.sql starts by revoking everything from assurance_app (so no stale grant survives).
-- Insert-only for history; update only where a row has a lifecycle (write-once rules are enforced by triggers).
grant select, insert on case_event, correction, check_run, form, agent_run, connector_call, supplier_change to assurance_app;
grant select, insert, update on case_file, waiver, approval, payment, task, notification, event, agent_run, connector,
  contact, crm_link, import_batch, app_user, user_session, connector_call to assurance_app;
grant update on supplier to assurance_app;
grant insert on supplier to assurance_app;
grant delete on connector to assurance_app;   -- removing a customer tool; its call history stays
grant update (status, decided_by, decided_at) on supplier_change to assurance_app;
grant select, insert, update on admin_request to assurance_app;
revoke all on function resolve_session(text) from public;
grant execute on function resolve_session(text) to assurance_app;
revoke all on function claim_events(int, int) from public;
grant execute on function claim_events(int, int) to assurance_app;
-- Agents and knowledge layer (0005): embeddings and turns are insert-only; a conversation's title/updated_at change.
grant select, insert on chunk_embedding, conversation_turn to assurance_app;
grant select, insert, update on conversation to assurance_app;
-- Company data sources (0007): administrators add, change and remove them.
grant select, insert, update, delete on data_source to assurance_app;

-- Hosted Postgres (Supabase) exposes the public schema through its REST API to the anon/authenticated roles, and grants
-- them every new table by default. This app never uses that API: take everything away from those roles, every run.
do $$
declare r text;
begin
  foreach r in array array['anon', 'authenticated'] loop
    if exists (select from pg_roles where rolname = r) then
      execute format('revoke all on all tables in schema public from %I', r);
      execute format('revoke all on all sequences in schema public from %I', r);
      execute format('revoke all on all functions in schema public from %I', r);
      execute format('alter default privileges in schema public revoke all on tables from %I', r);
      execute format('alter default privileges in schema public revoke all on sequences from %I', r);
      execute format('alter default privileges in schema public revoke all on functions from %I', r);
    end if;
  end loop;
end $$;
