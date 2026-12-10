-- Agents and knowledge layer: chunk embeddings (vector search), assistant conversations, scheduled-job runs.

-- One embedding per chunk and model. Insert-only (like chunk): a new model adds rows, old rows stay for comparison.
-- The column has no fixed dimension so any embedding model fits; queries only compare rows of one model.
-- shortcut: no ANN index (exact scan per model); add an HNSW index on (embedding::vector(N)) once the model is fixed
-- and the corpus passes ~100k chunks.
create table if not exists chunk_embedding (
  tenant_id   text not null,
  document_id text not null,
  chunk_no    int not null,
  model       text not null,
  dim         int not null,
  embedding   vector not null,
  created_at  timestamptz not null default now(),
  primary key (tenant_id, document_id, chunk_no, model),
  foreign key (tenant_id, document_id, chunk_no) references chunk
);
create index if not exists chunk_embedding_model_idx on chunk_embedding (tenant_id, model);

-- Assistant conversations: one owner (the signed-in person or token), turns are insert-only history.
create table if not exists conversation (
  tenant_id       text not null,
  conversation_id text not null,
  owner           text not null,
  title           text not null,
  created_at      timestamptz not null default now(),
  updated_at      timestamptz not null default now(),
  primary key (tenant_id, conversation_id)
);
create index if not exists conversation_owner_idx on conversation (tenant_id, owner, updated_at desc);

create table if not exists conversation_turn (
  tenant_id       text not null,
  conversation_id text not null,
  turn_no         int not null,
  role            text not null check (role in ('user', 'assistant')),
  content         text not null,
  data            jsonb not null default '{}',   -- assistant: agents, tool calls, citations, proposed actions, mode
  run_id          text,
  created_at      timestamptz not null default now(),
  primary key (tenant_id, conversation_id, turn_no),
  foreign key (tenant_id, conversation_id) references conversation
);

do $$
declare t text;
begin
  foreach t in array array['chunk_embedding', 'conversation', 'conversation_turn'] loop
    execute format('alter table %I enable row level security', t);
    execute format('alter table %I force row level security', t);
    execute format('drop policy if exists tenant_isolation on %I', t);
    execute format($p$create policy tenant_isolation on %I using (tenant_id = (select current_setting('app.tenant', true)))
                      with check (tenant_id = (select current_setting('app.tenant', true)))$p$, t);
  end loop;
end $$;

-- Scheduled jobs (freshness: embeddings, sanctions refresh, master-data drop folder). Not tenant data: written by the
-- scheduler with the owner role only.
create table if not exists job_run (
  id          bigserial primary key,
  job         text not null,
  tenant_id   text,
  status      text not null check (status in ('running', 'done', 'failed', 'skipped')),
  detail      jsonb not null default '{}',
  started_at  timestamptz not null default now(),
  finished_at timestamptz
);
create index if not exists job_run_job_idx on job_run (job, started_at desc);
