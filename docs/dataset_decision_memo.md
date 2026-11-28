> **Status (2026-11-23): SUPERSEDED for the core dataset.** Locked decision: Wide World Importers (Microsoft sample company, MIT) as the ERP backbone + a small scenario-focused document generator; the public datasets below are kept ONLY as external validation sets (FATURA, CUAD, CORD, RVL-CDIP, BPI 2019, OFAC). See docs/PLAN.md.

# Dataset Decision Memo (Phase 2 draft v0.4, 2026-11-23)

**Problem statement (proposed):** Invoice & Contract Assurance (Procure-to-Pay).
- **Goal:** stop paying invoices that break contract terms, skip the 3-way match, are duplicates, or go to sanctioned or financially weak vendors.
- **Users:** AP manager, controller, procurement risk.

All facts below were read from the official pages on 2026-11-23. "Not stated" means the page didn't say. **v0.3 correction:** FATURA is CC BY 4.0, not non-commercial.

## 1. Verified dataset facts

| # | Dataset | Role | Format | Download size | Records | License (as stated) | Real / synthetic | Download |
|---|---|---|---|---|---|---|---|---|
| 1 | **CUAD v1** | Contracts (PDF + labels) | ZIP (inner layout not shown on page; verify after download) | **105.9 MB** | **510 contracts, 13,000+ labels, 41 clause categories** | **CC BY 4.0** (Zenodo) | Real SEC EDGAR contracts | https://zenodo.org/records/4595826/files/CUAD_v1.zip (md5 c38f490a984420b8a62600db401fafd5); DOI 10.5281/zenodo.4595826 |
| 2 | **BPI Challenge 2019** | ERP purchase-to-pay log | IEEE-XES (XML), 1 file | **728.6 MB** (728,558,522 bytes) | **76,349 purchase documents, 251,734 items (cases), 1,595,923 events, 42 activities, 627 users**; year 2018 | **CC BY 4.0** | Real company (paints & coatings, NL). **Names, IDs and amounts anonymized** (amounts by a linear transform that keeps 0) | https://data.4tu.nl/file/35ed7122-966a-484e-a0e1-749b64e3366d/864493d1-3a58-47f6-ad6f-27f95f995828 (md5 4eb909242351193a61e1c15b9c3cc814); DOI 10.4121/uuid:d06aff4b-79f0-45e6-8ec8-e19730c248f1 |
| 3 | **FATURA v2** | Invoice images with field boxes | ZIP: JPG + JSON (original, COCO, HF formats) | **690.7 MB** | **10,000 invoices** (×2 backgrounds), 50 templates, **24 field classes** with bbox + text | **CC BY 4.0** | **Synthetic** (template-generated) | https://zenodo.org/records/10371464/files/FATURA2.zip (md5 4c9404462f22c5241eb1a290a02eb2a2) |
| 4 | **RVL-CDIP** | Real scanned business docs (unsorted inbox) | TIFF grayscale, max side 1000 px | **38.8 GB** total (we stream a subset) | **400,000 images, 16 classes** (letter, form, email, handwritten, advertisement, sci. report, sci. publication, specification, file folder, news article, budget, **invoice**, presentation, questionnaire, resume, memo) | **"other"**: derived from the Legacy Tobacco Document Library (UCSF terms). **Flag: research/demo use.** | Real scans | https://huggingface.co/datasets/aharley/rvl_cdip |
| 5 | **CORD v2** (optional) | Receipts with line items (expense claims) | Parquet with embedded images | **2.31 GB** | **1,000 receipts** (800/100/100); line items (name, count, price), subtotal, tax, total, word boxes | **CC BY 4.0** | Not stated (Indonesian store receipts per the original paper) | https://huggingface.co/datasets/naver-clova-ix/cord-v2 |
| 6 | **DocILE** (optional, gated) | Real invoices/orders with line items | PDF + OCR + JSON | Not stated | 6,680 annotated + 100k synthetic + ~1M unlabeled | Code MIT. **Data via access request, research only**; challenge rules restrict external datasets | Business documents | https://github.com/rossumai/docile (needs token from docile.rossum.ai) |
| 7 | **OFAC SDN list** | Sanctions screening | CSV (SDN.CSV, ADD.CSV, ALT.CSV, SDN_COMMENTS.CSV), XML, fixed-width, PDF; spec in DAT_SPEC.TXT | Not stated (small: KB–MB) | Not stated | US Treasury public data (terms not stated on page) | Real | https://sanctionslist.ofac.treas.gov/Home/static/sdn.html |
| 8 | **SEC Financial Statement Data Sets** | Vendor financial health | Quarterly ZIP of tab-delimited tables (SUB, NUM, TAG, PRE; spec PDF) | **62–122 MB per quarter** (e.g. 2026Q3 62.13 MB, 2025Q3 121.92 MB) | Not stated; covers Jan 2009–Sep 2026, updated quarterly | Free to access. **SEC fair-access rules: declare a User-Agent, max 10 req/s, no crawling** | Real | https://www.sec.gov/files/dera/data/financial-statement-data-sets/{YYYY}q{N}.zip |
| 9 | **USAspending** (later, optional) | Public spend benchmark | CSV zip via API | Not stated (large) | Not stated | No auth required (API docs) | Real | https://api.usaspending.gov/docs/endpoints |

**A real (non-synthetic) link exists:** CUAD contracts are SEC EDGAR exhibits, so their parties are SEC filers with CIKs. That means **CUAD → SEC financials joins on a real key**. Only the BPI ↔ CUAD vendor link has to be simulated.

## 2. Footprint (laptop scale)

| Source | Take | Raw on disk |
|---|---|---|
| CUAD | all 510 | ~0.1 GB zip (unzipped larger, includes PDFs) |
| BPI 2019 | all, converted to Parquet | 0.73 GB XES → est. < 0.15 GB Parquet |
| FATURA | 1,000–2,000 images | 0.69 GB zip |
| RVL-CDIP | ~200 per selected class, ~2–3k images via streaming | est. ~0.2–0.4 GB |
| CORD | optional | 2.31 GB |
| OFAC | full | MB |
| SEC FSDS | 4 quarters, filtered to CUAD CIKs | ~0.4 GB zips |
| **Total (core, no CORD)** | | **≈ 2–2.5 GB raw, Postgres ≈ 1–2 GB** |

## 3. Implementation the good way (pipeline design)

**Layers** (medallion pattern, mapped to the existing `data/` folders):
1. **Source** (`data/source/`): immutable downloads plus `manifest.yaml`. Per source: url, license, md5/sha256, version, retrieved_at, attribution text. Checksums are verified on every run.
2. **Raw** (`data/raw/`): extracted files, untouched.
3. **Staging** (Parquet): one typed table per source, 1:1 with the source, plus lineage columns `source_id`, `source_record_id`, `ingested_at`. Schema-validated.
4. **Curated** (PostgreSQL schemas `contracts`, `p2p`, `documents`, `reference`, `finance`): clean relational model with FKs.
5. **Linking** (`link` schema): vendor master and synthetic invoices. Every synthetic row is flagged `is_synthetic=true`.
6. **Serving**: read-only views and pgvector indexes. **These are the only objects the MCP server's DB role can read.**

**Per-source handling:**

| Source | Ingest method | Key transforms | Validation |
|---|---|---|---|
| CUAD | Download zip → unzip | PDF → **page-level text** (PyMuPDF) so we can cite pages; load clause labels (CSV/JSON) → `contracts.clause`; chunk by clause/section → embeddings | 510 docs loaded; each label span maps to a page; no empty pages |
| BPI 2019 | **Streaming XML parse** (lxml iterparse; avoid loading 728 MB into memory) → Parquet | Case attrs → `p2p.po_item` (vendor, spend area, item category, GR-based flag); events → `p2p.event` (activity, ts, user, value); derive `p2p.goods_receipt`, `p2p.invoice_receipt`, `p2p.payment` from activity names (confirm the 42 names after parsing) | Counts = 251,734 cases / 1,595,923 events; timestamps monotonic per case |
| FATURA | Download zip | Keep COCO JSON → `documents.field_truth` (bbox, text, class) | 24 classes present; every image has an annotation |
| RVL-CDIP | **HF streaming**, sample N per class, seeded | Save PNG + label → `documents.file` (sha256, mime, label) | Class balance; dedupe by hash |
| OFAC | Download CSV set on schedule; hash-compare for changes | Join SDN + ALT (aliases) + ADD (addresses) → `reference.sanctioned_party`; normalized names for fuzzy match | Row counts vs previous run; schema per DAT_SPEC.TXT |
| SEC FSDS | Download N quarters (respect User-Agent and rate limit) | Filter SUB by CIKs of CUAD parties; pivot NUM → current ratio, debt/equity, revenue trend → `finance.vendor_ratio` | Spec PDF field names; CIKs match CUAD parties |
| Linking + synthetic | Seeded generator | `link.vendor_master`: BPI vendor → CUAD contract (matched by spend area ↔ contract type) → CIK. Render **invoice PDFs and degraded scan images from real BPI line items**. Inject duplicates, off-contract terms, post-termination invoices, invoice-before-GR, sanctions look-alikes, prompt-injection text. Build the **AP inbox** folder (mixed, mis-named files). | FK integrity; every injected case logged in `eval.ground_truth`; PII scan; same seed → same output |

**Cross-cutting rules:**
- Every step is **idempotent** and re-runnable (reuse the existing hash-cache pattern from `scripts/ingest_sop_pinecone.py`).
- Large binaries (PDFs, images) **stay on disk**. Postgres stores only metadata, extracted text and OCR, keyed by sha256.
- Attribution file generated from the manifest (CC BY requirement).
- The golden eval set is **generated from labels and injected truth**, never hand-typed.

## 4. Open flags
- RVL-CDIP license "other" (UCSF terms): demo/research only.
- DocILE needs an access request and is research only.
- BPI amounts are anonymized: relative comparisons are valid, but they aren't real euros.
- OFAC file sizes and record counts weren't stated: confirm on first download.
- CUAD's inner zip layout wasn't shown on the page: confirm on first download.
