# QuietAudit

**Invoice, procurement and audit automation.** The audit runs quietly; people make the call.

Try it: **https://quietaudit.vercel.app**. Press *Take the guided tour* (or *Skip the tour and open the demo*) to use the
full product with a sample company, no sign-up. Switch roles from the bar at the top to see what a clerk, auditor,
payments officer or manager sees.

Takes in supplier paperwork in any common form (PDF, scans and photos, spreadsheets, CSV, text, voice notes), opens a
case for each item, works out what it is (payment request, return, purchase order, stuck stock, error report, hazard,
other), routes it to the right team with a due date, checks it against purchase orders, deliveries, contracts and
earlier invoices, fills the company form, writes a pre-audit summary, and puts it in front of a human auditor.
Approved invoices join a payment queue; a person releases each payment. The system never moves money.

Every decision shows its evidence with the file and page or row it came from. Code decides money (exact decimals);
AI helps summarise and answer questions, with citations, and can never sign anything off.

The browser UI works on phones, tablets and wide screens, follows the system light or dark setting (with a switch in
the top bar), and marks features that are not built yet as *Soon* in the sidebar.

The same service layer is reachable three ways: the HTTP API on `http://127.0.0.1:8000` (which the browser UI in
`ui/` uses), and an MCP server for AI agents on `http://127.0.0.1:8765/mcp` (or stdio).

## Layout and deployment

```
src/          Python API, workers, agents, MCP server (one Docker image). No UI.
  api/          HTTP API (FastAPI)            services/   business logic, one call path
  core/         checks engine, money, policy  workflow/   case state machines
  agents/       AI assistant and specialists  retrieval/  keyword, vector and hybrid search
  ingest/ parsers/ extraction/                document intake, OCR, field extraction
  mcp_server/   MCP tools for AI agents       integrations/ CRM and customer tools
tests/        pytest suite (unit + integration against Postgres)
scripts/      start script, SQL schema and migrations
config/       AI models, tenants
data/         reference data, policy, evaluation labels (generated data is git-ignored)
ui/           Static browser UI (HTML/CSS/JS, no build step), deployed on Vercel. Talks to the API only through /v1.
```

| Part | Where | Free tier |
|---|---|---|
| UI | Vercel, https://quietaudit.vercel.app (`ui/vercel.json` forwards `/v1/*` to the API) | Hobby |
| API, workers, scheduler, MCP | Docker on EC2 (Mumbai, t3.small, Elastic IP), HTTPS by Caddy at `52-66-147-171.sslip.io` | AWS credit |
| Postgres (records, RLS per company) | Supabase, Mumbai, session pooler | 500 MB |
| Files (originals, OCR cache) | Cloudflare R2, bucket `clearledger-files` | 10 GB |
| Vectors | Pinecone, index `clearledger-chunks`, one namespace per company | Starter |
| Models, OCR, speech, embeddings | Gemini, Groq, Cerebras, OpenRouter, Voyage (`config/ai.yaml`) | free tiers |

The server keeps no data: it can be replaced at any time.

Deploy the backend (from the repo root, production settings in the git-ignored `.env.prod`):

```bash
rsync -az --delete --exclude '.*/' --exclude tests --exclude ui --exclude docs --exclude backups --exclude '.env*' --include 'data/' --include 'data/reference/***' \
  --include 'data/policy/***' --include 'data/generated/' --include 'data/generated/*/' --include 'data/generated/*.json' \
  --include 'data/generated/*/*.json' --include 'data/generated/*/*.yaml' --exclude 'data/**' ./ ubuntu@52.66.147.171:~/backend/
ssh ubuntu@52.66.147.171 'umask 077; cat > ~/backend/.env' < .env.prod
ssh ubuntu@52.66.147.171 'cd ~/backend && docker compose -f compose.yaml -f compose.prod.yaml up -d --build'
```

The server's `init` service applies schema migrations on every start. Demo documents are loaded once from a workstation
(`set -a; . ./.env.prod; set +a; uv run python -m load_samples`). Deploy the UI with `vercel deploy --prod` in `ui/`.

## Run locally (one command)


```bash
./scripts/start.sh
```

It creates `.env` with random secrets if missing, then builds and starts Postgres, a one-shot `init` (migrations,
reference data, demo documents in every format, demo users), the API, the workflow worker, the MCP server, a local
CRM stand-in and an example customer tool. Everything binds to 127.0.0.1. The first start runs OCR and
speech-to-text over the demo set and takes several minutes.

The local API is on **http://127.0.0.1:8000** (API only, docs at `/docs`). The UI is the
separate `ui/` (deployed at https://quietaudit.vercel.app, which talks to the hosted API). Choose company `wwi` or `nwt`, and sign in as `clerk`, `auditor`, `payments`,
`manager`, `admin`, `warehouse`, `procurement`, `safety` or `finops`. The demo password is printed by the script
(it is `DEMO_PASSWORD` in `.env`).

The sections below describe the original invoice-assurance core, which the platform builds on.

Get a token (tokens are stored hashed; the plaintext is printed once):

```bash
docker compose run --rm init python -m load_reference token wwi alice agent     # tenant, principal, role
TOKEN=...   # the printed value
curl -s 127.0.0.1:8000/health
curl -s -H "Authorization: Bearer $TOKEN" -F file=@some-invoice.pdf 127.0.0.1:8000/v1/documents
curl -s -H "Authorization: Bearer $TOKEN" "127.0.0.1:8000/v1/search?q=termination+notice&k=3"
curl -s -H "Authorization: Bearer $TOKEN" 127.0.0.1:8000/v1/invoices/<document_id>/evaluation
```

Roles: `agent`/`analyst` (read, write), `approver` (read, write, decide), `auditor` (read, audit). The tenant always comes
from the token, never from a request.

### Without Docker (development)

Needs Python 3.12 and [uv](https://docs.astral.sh/uv/); Postgres still comes from compose.

```bash
uv sync
COMPOSE_PROFILES=localdb docker compose up -d --wait postgres
uv run python -m datagen.generate_scenarios     # sample PDFs into data/generated (deterministic)
uv run python -m load_reference         # schema, OFAC list, vendor master + contract register per tenant
uv run python -m load_samples           # ingest every sample PDF through the real ingestion service
uv run python -m api.app                # http://127.0.0.1:8000  (OpenAPI docs at /docs)
uv run python -m mcp_server.server --http      # http://127.0.0.1:8765/mcp, bearer token required
ASSURANCE_TOKEN=... uv run python -m mcp_server.server   # stdio, for a local MCP client
```

## Test

```bash
uv run pytest -q
```

- Unit tests run anywhere. Integration tests need Postgres (compose); they create and use their own database,
  `assurance_test`, and never write to the dev database. They skip cleanly when Postgres is not running.
- `tests/test_decisions_baseline.py` is the regression gate: it scores the dev database (after `load_samples`)
  against the labels in `data/eval` and requires native-PDF accuracy ≥ the pre-refactor baseline (1.0 on the
  115-invoice test split) and **zero unsafe approvals**. Only the test reads the labels; the product never does
  (`tests/test_boundaries.py` enforces that).
- `tests/test_wwi_snapshot.py` needs the optional live ERP (below) and skips otherwise.

## Architecture

```
   browser UI (ui/, on Vercel)
                       |
            HTTP API (api/app.py)          MCP server (mcp_server/server.py)
                       \                     /        thin typed wrappers, no logic
                        services/runtime.py           token -> principal -> scope -> rate limit
                        (one call path)               -> tenant transaction (RLS) -> operation -> audit
                     /          |            \
       services/ingest.py  services/queries.py  retrieval/ (Retriever: keyword = Postgres FTS)
              |                  |
   ingest/registry.py      core/engine.py (checks, Decimal money, fail closed)
   -> parsers/pdf.py       core/policy.py (exception codes -> severity -> decision)
   -> ingest/schema.py     reference/ (ERP snapshot, OFAC list, registers; each with as_of)
   -> extraction/ (classify, invoice fields with page + bbox)
   -> ingest/chunk.py (page-bounded passages)
                     \             /
                Postgres 16: document, chunk, invoice, supplier, contract, reference_load,
                sanctions_*, api_token (hashes), audit_event (append-only, hash-chained)
```

Dummy and evaluation data come from `src/datagen/` (generator, planner, PDF renderer, validator, label oracle). It writes `data/generated` and `data/eval`. Product code never imports `datagen` and never reads `data/eval`, and `tests/test_boundaries.py` enforces both.

**Ingestion** (`services/ingest.py`), one service for API upload, the MCP `document_ingest` tool and the sample loader:

1. **Validate:** file name, size limit, non-empty. MCP paths must resolve inside `INGEST_DIR`.
2. **Dedupe:** `sha256` per tenant. Sending the same file again returns `already_ingested`.
3. **Detect the format** by magic bytes, and pick the registered parser.
4. **Parse** into `document/v1` (`ingest/schema.py`): pages plus text segments with a bounding box and confidence.
   - Image-only pages are OCR'd in a separate, time-limited worker process.
   - Results are cached by content hash and parser version.
5. **Classify:** invoice, credit note, quote, statement, contract or other.
   - Invoices get field extraction with provenance, plus `missing_fields`.
   - Contracts are linked to the register by contract number.
6. **Chunk** into page-bounded passages, so each search hit can cite its page.
7. **Store** the original file, then insert the document, chunks and invoice in one tenant transaction.

The app's database role can only insert these rows, never update or delete them.

**Refusals** are explicit, with an HTTP status:
- `EMPTY_FILE`
- `TOO_LARGE`
- `BAD_FILENAME`
- `BAD_PATH`
- `UNSUPPORTED_FORMAT`
- `CORRUPT`
- `ENCRYPTED`
- `TOO_MANY_PAGES`
- `NO_TEXT`
- `OCR_TIMEOUT`

Every error, from either interface, uses one envelope: `{code, message, retryable, request_id}`.

**Evaluation** (`assurance_evaluate_invoice`, `GET /v1/invoices/{id}/evaluation`) runs these checks:
- arithmetic
- duplicates, including the same invoice resent as a different file
- PO / 3-way match against the ERP snapshot
- contract price, payment terms and tax
- bank details against the vendor master
- OFAC sanctions screening

The response lists the reference sources used, each with its `as_of` date. If a source is missing or unreadable, the check is reported under `checks_not_performed` (`REFERENCE_UNAVAILABLE`) and the invoice is held. A missing check is never reported as passed.

**Security:**
- Bearer tokens are stored as sha256 hashes and carry role-based scopes.
- Postgres row-level security is forced on every tenant table. The app role has no BYPASSRLS, and a forgotten tenant setting returns no rows.
- Per-principal rate limit.
- Upload and path validation.
- PDF text is treated as untrusted data: it is never executed or followed, and search results are marked `untrusted_content`.
- Every call is audited in a hash chain.

**Reference data** (`data/reference/manifest.yaml`):
- The ERP snapshot (a read-only extract of the WWI sample database) and the OFAC SDN list (public domain) are committed, each with its `as_of` date and sha256.
- Each tenant's vendor master and contract register live in `data/generated/<tenant>/`, with their own `reference_manifest.yaml`.
- The live SQL Server ERP is optional (`docker compose --profile erp …`). It is read through a read-only login (`scripts/mssql_readonly.sql`), never `sa`.

### API endpoints

| Method | Path | Scope |
|---|---|---|
| GET | `/health` (no token: DB, OFAC list + as_of, parsers) | – |
| POST | `/v1/documents` (multipart `file`) → 201 ingested / 200 already ingested | write |
| GET | `/v1/documents`, `/v1/documents/{id}`, `/{id}/classification`, `/{id}/file` | read |
| GET | `/v1/search?q=&doc_type=&supplier_id=&k=` (passages with filename + page) | read |
| GET | `/v1/invoices/{id}`, `/fields`, `/evaluation`, `/duplicates` | read |
| GET | `/v1/contracts/search?q=`, `/v1/contracts/{supplier_id}?as_of=` | read |
| GET | `/v1/purchase-orders/{po}`, `/v1/suppliers/{id}`, `/v1/suppliers/{id}/history` | read |
| POST | `/v1/sanctions/screen` `{"name": ...}` | read |
| GET | `/v1/reference`, `/v1/policy` | read |

### MCP surface

**Tools.** The first 12 keep their v0.1 contracts, which `tests/snapshots/mcp_tools.json` pins.
- `intake_list_new`, `intake_classify_document`, `intake_detect_duplicate`
- `invoice_extract_fields`, `invoice_get`, `assurance_evaluate_invoice`
- `contract_get_terms`, `contract_search_clauses`
- `erp_get_purchase_order`, `erp_supplier_history`
- `vendor_get_profile`, `vendor_screen_sanctions`
- New in this version: `document_ingest`, `documents_search`, `reference_status`

**Resources:**
- `policy://ap-policy`
- `schema://canonical`
- `contract://{id}` (page-numbered text)
- `supplier://{id}`
- `invoice://{id}/document` (the PDF)

There are also 4 prompts.

## How to add a new format

A new format is one module, its tests and one registration. Core code does not change.

1. Write `src/parsers/<format>.py` with a class that has:
   - `name`, `version`, `mime` and `extension`
   - `sniff(head: bytes) -> bool`: recognise the format from its first 1 KB
   - `parse(data: bytes, limits) -> ParsedDocument`: return `document/v1` pages and segments (page, text, bbox in 0..1, confidence). Raise `IngestError` with a code from `ingest/errors.py` for bad input, and respect `limits.max_pages`.

   End the module with `register(YourParser())`.
2. Register it by adding the module to `PARSER_PLUGINS`, for example `PARSER_PLUGINS=["parsers.pdf","parsers.docx"]` in `.env`.
3. Add tests: good files, each refusal, and a round-trip through `ParsedDocument.to_json`/`from_json`.

Classification, extraction, chunking, search, dedupe, storage, the API and the MCP tools then work unchanged. `tests/test_extensibility.py` proves this. It defines a throwaway "dummy ledger" format inside the test, registers it through settings, and runs it through ingest, dedupe, search with page citations and document metadata.

Retrievers implement the `Retriever` protocol in `retrieval/` and are selected with `RETRIEVER=`: `keyword` (Postgres full-text) or `hybrid` (full-text plus embeddings, stored in pgvector or Pinecone). The API and MCP contracts do not change.

## Known limits

- Invoice field extraction is tuned to the generator's three supplier layouts. An unknown layout is held, never paid, and `missing_fields` lists exactly what could not be read.
- Contract terms come from the contract register. Contract PDFs are ingested, linked and searchable, but their terms are not parsed from the text.
- Scanned pages and images are read by cloud vision models (`config/ai.yaml`); only image-only pages are sent.
- Uploads are timestamped on arrival. Samples keep their generated arrival times.
