# Competitor Teardown: open-source AP agents (2026-11-23)

The three repos were cloned read-only and none of their code was run. Every finding was checked against the source code, not the README.

| | invoice-ap-agent | ledgic | praetor |
|---|---|---|---|
| Repo | https://github.com/tahasiddiquii/invoice-ap-agent | https://github.com/alihdrndm/ledgic | https://github.com/adityasinghin01-hash/praetor |
| Maturity | Small demo (~450 LOC Python CLI) | **Production-grade** (FastAPI + Next.js + Supabase) | Hackathon prototype, deep on security |
| Data | 12 synthetic text invoices, 5 POs | Synthetic seeded company: 10 vendors, ~185 items, 4 PDF layouts, degraded photos | 350 synthetic invoices + 700-case attack benchmark |
| LLM role | Extraction only (regex by default) | Extraction + drafting; code decides money | Reader returns **span IDs only**; code decides |
| 3-way match | Yes (basic, no cumulative tracking) | Yes (Decimal math, contract price takes precedence) | No (PO amount check only) |
| Contract compliance | No | Unit price only, clause-level refs, no pages | No |
| Duplicates | Exact ID only | **Weighted score + image hash** | Seen-ID only |
| Sanctions | No | No | No |
| MCP server | No | **Yes**: 8 tools, scoped hashed tokens, rate limit | No |
| Multi-tenant | No | **Row-level security on every table** | Tenant-keyed tables |
| Audit | No | **Hash-chained, append-only** | Append-only notes |
| Prompt-injection defense | None | One prompt line + "money guard" | **Strongest**: span grounding, taint tags, second non-LLM extractor, fail-closed gate |
| Eval | Golden JSONL + CI gate (but circular) | ~297 tests + pgTAP, but extraction eval is **simulated** | Attack-success vs utility benchmark (simulated fooled reader) |

## Ideas we will adopt
1. **The LLM extracts and explains; deterministic code decides money.** All three repos do this.
2. **CI safety gate:** `unsafe_auto_approvals == 0` fails the build (invoice-ap-agent).
3. **Hard and soft exception codes:** hard means reject, soft means hold (invoice-ap-agent).
4. **Money guard:** reject any AI text containing a $ figure not produced by deterministic code (ledgic).
5. **Tenant injected from the auth context, never chosen by the model.** RLS plus read-only DB transactions for tools (ledgic).
6. **MCP hygiene:** hashed scoped tokens (`read` / `decide`), per-token rate limits, read-only/destructive tool annotations (ledgic).
7. **Hash-chained audit log** with no update or delete allowed (ledgic).
8. **Writes only via controlled procedures** that check role, approval limit and segregation of duties (ledgic).
9. **Weighted duplicate score:** amount + date + lines + invoice-number similarity + image hash (ledgic).
10. **Per-field provenance:** page, bbox, confidence, source doc hash (ledgic + praetor).
11. **Reference-not-value grounding:** the model points at text spans and code copies the value, so injected text can't put new values into decisions (praetor).
12. **Fail closed:** missing data or no model means escalate, never approve (praetor).
13. **Benchmark measures utility as well as safety:** include benign look-alikes and decoys, not only attacks (praetor).
14. **LLM cost budget with fallback modes** (ledgic).

## Where we differentiate (gaps in all three)
- **Sanctions screening** (OFAC) is in none of them.
- **Contract-term compliance with page citations:** payment terms, expiry and post-termination billing, not just unit price.
- **Multi-format inbox:** CSV, scanned images and mixed unsorted files, with classification and dedupe.
- **One MCP tool family per input type**, instead of a single generic tool set.
- **A real golden-set eval of the live model:** per-field extraction accuracy and decision accuracy, never simulated.
- **Defense-in-depth injection tests across all fields**, not just one.
- **Observability:** tracing + metrics (ledgic and invoice-ap-agent have none; praetor's is optional).
