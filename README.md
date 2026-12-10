# QuietAudit

**The audit runs quietly. You make the call.**

QuietAudit checks every supplier invoice against your purchase orders, deliveries, contracts and supplier records
before anyone has to look. People approve; the system never moves money.

**Live demo:** https://quietaudit.vercel.app (no sign-up: take the guided tour or skip straight into a sample company)

---

## What it does

1. **Takes in anything.** PDFs, scans and photos, spreadsheets, CSV, text files and voice notes.
2. **Opens a case.** Works out what each document is (invoice, return, purchase order, hazard report…) and routes it
   to the right team with a due date.
3. **Checks it.** Arithmetic, duplicates, 3-way match, contract prices and terms, changed bank details and sanctions
   screening. Every finding points to the file and page or row it came from.
4. **Hands it to a person.** An auditor sees a pre-audit summary and decides. Approved invoices join a payment queue,
   and a person releases each payment.

**Code decides money, AI assists.** All amounts are exact decimals checked by plain code. AI reads scans, summarises
and answers questions with citations, but it can never approve anything.

## How it works

```
 Browser (ui/, on Vercel)
        │  /v1/*
        ▼
 FastAPI ───────────────┐            MCP server (for AI agents)
        │               │                    │
        ▼               ▼                    ▼
   services/  ── one call path: token → role → rate limit → company-scoped transaction → audit log
        │
        ├── ingest + parsers     read files, OCR, speech-to-text
        ├── core                 checks engine and payment policy (fails closed)
        ├── workflow             case states and hand-offs between teams
        ├── agents               AI assistant with tools and citations
        └── retrieval            keyword, vector and hybrid search
        │
        ▼
 Postgres (row-level security per company) · Pinecone (vectors) · R2 (files)
```

- **Multi-company.** Every table is locked to one company by Postgres row-level security. A request without a
  company sees nothing.
- **Tamper-evident.** Every action is written to a hash-chained audit log.
- **Fail closed.** If a check can't run (a missing reference file, say), the invoice is held, never passed.
- **Untrusted input.** Text inside documents is treated as data and never followed as instructions.

## Tech stack

| Part | Built with |
|---|---|
| UI | Plain HTML, CSS and JavaScript (no build step), hosted on Vercel |
| API | Python 3.12, FastAPI, Uvicorn, Pydantic |
| Database | Postgres with row-level security (Supabase in production) |
| Search | Postgres full-text search, Voyage embeddings, pgvector or Pinecone |
| AI | Gemini, Groq, Cerebras and OpenRouter models with automatic fallback ([config/ai.yaml](config/ai.yaml)) |
| Agents | MCP server with 27 tools, plus agent-to-agent (A2A) endpoints |
| Files | Cloudflare R2 |
| Hosting | Docker Compose on AWS EC2, HTTPS by Caddy |

## Run it locally

You need Docker.

```bash
./scripts/start.sh
```

This creates a `.env` with fresh secrets, starts Postgres and every service, and loads demo data. The first run
takes a few minutes while it reads the sample documents.

- API: http://127.0.0.1:8000 (interactive docs at `/docs`)
- MCP server: http://127.0.0.1:8765/mcp
- Sign in to company `wwi` or `nwt` as `clerk`, `auditor`, `payments`, `manager`, `admin`, `warehouse`,
  `procurement`, `safety` or `finops`. The script prints the demo password.

The web app in `ui/` talks to the hosted API. To use it with your local API, change the two URLs in
`ui/vercel.json` and run `vercel dev` inside `ui/`.

## Tests

Needs [uv](https://docs.astral.sh/uv/).

```bash
uv run pytest -q
```

233 tests. Unit tests run anywhere. Integration tests use their own throwaway database and skip if Postgres isn't
running. `tests/test_decisions_baseline.py` is the safety gate: decision accuracy must not drop, and there must be
zero unsafe approvals.

## Deploy

**UI:** run `vercel deploy --prod` inside `ui/`.

**Backend:** run this in the project root. It copies the code and `.env.prod` to the server, then rebuilds.

```bash
rsync -az --delete --exclude '.*/' --exclude tests --exclude ui --exclude docs --exclude backups --exclude '.env*' \
  --include 'data/' --include 'data/reference/***' --include 'data/policy/***' --include 'data/generated/' \
  --include 'data/generated/*/' --include 'data/generated/*.json' --include 'data/generated/*/*.json' \
  --include 'data/generated/*/*.yaml' --exclude 'data/**' ./ ubuntu@52.66.147.171:~/backend/
ssh ubuntu@52.66.147.171 'umask 077; cat > ~/backend/.env' < .env.prod
ssh ubuntu@52.66.147.171 'cd ~/backend && docker compose -f compose.yaml -f compose.prod.yaml up -d --build'
```

The server stores no data, so it can be replaced at any time. Database migrations run on every start.

## Project structure

```
src/
  api/            HTTP API
  services/       business logic (one call path for API and MCP)
  core/           checks engine, money and payment policy
  workflow/       case states
  agents/         AI assistant and specialists
  retrieval/      search
  ingest/  parsers/  extraction/    reading documents
  mcp_server/     tools for AI agents
  integrations/   CRM and customer tools
tests/            pytest suite
scripts/          start script, SQL schema and migrations
config/           AI models and companies
data/             reference data, payment policy, evaluation labels
ui/               the web app
```

## Adding a file format

Write one parser in `src/parsers/` with `sniff()` and `parse()`, register it, and add it to `PARSER_PLUGINS`.
Classification, search, the API and the MCP tools pick it up unchanged. `tests/test_extensibility.py` proves it.

## Known limits

- Invoice field extraction is tuned to the three supplier layouts in the sample data. Unknown layouts are held, with
  the missing fields listed.
- Contract terms come from the contract register, not from reading the contract PDF.
- Payments are queued for a person to release; there is no connection to a real bank.
