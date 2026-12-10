"""The one ingestion service (API upload, MCP ingest tool and the sample loader all call `ingest`):

  validate -> detect format -> parse (plugin) -> normalise (document/v2) -> classify -> extract (invoices)
  -> chunk -> store file + index, in one tenant transaction.

Idempotent: a file is identified by its sha256 within the tenant; sending it again returns the existing document.
Insert-only: ingestion never updates or deletes anything. The slow part (parsing/OCR) runs outside any
transaction and is cached by content hash + parser version."""

import hashlib
import json
import os
import re
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

from psycopg.types.json import Jsonb

import storage

from core.engine import norm_name
from extraction.classify import VERSION as CLASSIFIER_VERSION
from extraction.case_class import VERSION as CASE_CLASS_VERSION
from extraction.case_class import case_class
from extraction.classify import classify, contract_number
from extraction.invoice import EXTRACTOR_VERSION, extract_invoice, for_engine, missing_fields
from ingest.chunk import chunks
from ingest.errors import IngestError
from ingest.registry import Parser, parser_for
from ingest.schema import ParsedDocument, full_text
from services import cases
from services.runtime import Ctx

SOURCES = ("api", "mcp", "sample")
MAX_NAME = 200


EXECUTABLE = {".exe", ".dll", ".com", ".scr", ".msi", ".bat", ".cmd", ".ps1", ".vbs", ".js", ".jar", ".sh", ".app", ".elf", ".so"}


def clean_filename(name: str) -> str:
    """Display name only: last path component, no control characters. Never used to build a path."""
    base = re.split(r"[\\/]", name or "")[-1].strip()
    if not base or len(base) > MAX_NAME or base in (".", "..") or any(unicodedata.category(c).startswith("C") for c in base):
        raise IngestError("BAD_FILENAME", f"File name must be 1-{MAX_NAME} printable characters.")
    return base


def read_allowed(base_dir: str, rel_path: str, max_bytes: int) -> tuple[str, bytes]:
    """Read a file for the MCP ingest tool: only regular files inside `base_dir` (after resolving symlinks and ..)."""
    root = Path(base_dir).resolve()
    target = (root / rel_path).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise IngestError("BAD_PATH", f"Path must name a file inside the ingest folder ({base_dir}).")
    if target.stat().st_size > max_bytes:
        raise IngestError("TOO_LARGE", f"File is larger than {max_bytes // 2**20} MB.")
    return target.name, target.read_bytes()


def _parse_cached(parser: Parser, data: bytes, sha: str, settings) -> ParsedDocument:
    key = f"{sha}-{parser.name}-{parser.version}.json"
    cached = storage.get(settings, "cache", key)
    if cached is not None:
        try:
            return ParsedDocument.from_json(json.loads(cached))
        except (ValueError, KeyError):
            pass  # stale or damaged cache entry: parse again
    doc = parser.parse(data, settings)
    storage.put(settings, "cache", key, json.dumps(doc.to_json()).encode())
    return doc


def _store(settings, tenant: str, sha: str, ext: str, data: bytes) -> str:
    rel = f"{tenant}/{sha}.{ext}"  # tenant ids and sha256 are validated identifiers: no user text in the path
    storage.put(settings, "store", rel, data)
    return rel


def _existing(conn, sha: str) -> dict | None:
    return conn.execute("select document_id, sha256, filename, doc_type, received_at from document where sha256 = %s", (sha,)).fetchone()


def ingest(ctx: Ctx, filename: str, data: bytes, source: str, received_at: datetime | None = None) -> dict:
    s = ctx.svc.settings
    assert source in SOURCES
    name = clean_filename(filename)
    if not data:
        raise IngestError("EMPTY_FILE", "The file is empty.")
    if Path(name).suffix.lower() in EXECUTABLE:
        raise IngestError("UNSUPPORTED_FORMAT", f"{Path(name).suffix} files are programs, not documents; they are never accepted.")
    if len(data) > s.max_upload_mb * 2**20:
        raise IngestError("TOO_LARGE", f"File is {len(data) / 2**20:.1f} MB; the limit is {s.max_upload_mb:g} MB.")
    sha = hashlib.sha256(data).hexdigest()
    with ctx.tx() as conn:
        if (row := _existing(conn, sha)):
            return {"status": "already_ingested", "sha256": sha, **_summary(row)}

    parser = parser_for(data)
    doc = _parse_cached(parser, data, sha, s)
    cls = classify(doc)
    text = full_text(doc.segments)
    klass = case_class(cls["doc_type"], cls["confidence"], text)
    # Structured fields for anything that bills, credits or orders, whatever the format (PDF, image, spreadsheet...).
    kind = {"invoice": "invoice", "credit_note": "credit_note", "purchase_order": "purchase_order"}.get(cls["doc_type"]) or \
        {"payment_request": "invoice", "return": "credit_note", "purchase_order": "purchase_order"}.get(klass["class"])
    extraction = extract_invoice(doc.segments) if kind else None
    pieces = chunks(doc)
    stored = _store(s, ctx.p.tenant_id, sha, parser.extension, data)
    document_id = f"doc-{sha[:16]}"

    with ctx.tx() as conn:
        supplier_id = contract_id = None
        if extraction:
            names = {norm_name(r["name"]): r["supplier_id"] for r in conn.execute("select name, supplier_id from supplier where onboarded")}
            supplier_id = names.get(norm_name(extraction["fields"].get("supplier_name") or ""))
        elif cls["doc_type"] == "contract" and (number := contract_number(doc)):
            if (c := conn.execute("select contract_id, supplier_id from contract where contract_id = %s", (number,)).fetchone()):
                contract_id, supplier_id = c["contract_id"], c["supplier_id"]
        pipeline = f"{doc.parser}+{CLASSIFIER_VERSION}+{CASE_CLASS_VERSION}" + (f"+{EXTRACTOR_VERSION}" if extraction else "")
        inserted = conn.execute(
            "insert into document (tenant_id, document_id, sha256, filename, mime, size_bytes, stored_path, source, ingested_by,"
            " received_at, pipeline, schema_version, page_count, ocr_pages, doc_type, doc_type_confidence, doc_type_signals,"
            " supplier_id, contract_id, parsed) values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
            " on conflict (tenant_id, sha256) do nothing returning document_id",
            (ctx.p.tenant_id, document_id, sha, name, doc.mime, len(data), stored, source, ctx.p.principal,
             received_at or datetime.now(UTC), pipeline, doc.schema_version, doc.page_count, doc.ocr_pages, cls["doc_type"],
             cls["confidence"], cls["signals"], supplier_id, contract_id, Jsonb(doc.to_json()))).fetchone()
        if inserted is None:  # the same file arrived concurrently and won the race
            return {"status": "already_ingested", "sha256": sha, **_summary(_existing(conn, sha))}
        with conn.cursor() as cur:
            cur.executemany("insert into chunk (tenant_id, document_id, chunk_no, page, text) values (%s,%s,%s,%s,%s)",
                            [(ctx.p.tenant_id, document_id, n, page, text) for n, (page, text) in enumerate(pieces)])
        invoice = None
        if extraction:
            fields = for_engine(extraction)
            invoice = {"supplier_id": supplier_id, "missing_fields": missing_fields(extraction),
                       "low_confidence": extraction["low_confidence"]}
            conn.execute("insert into invoice (tenant_id, invoice_id, supplier_id, fields, extractor, extraction, missing_fields, kind)"
                         " values (%s,%s,%s,%s,%s,%s,%s,%s)",
                         (ctx.p.tenant_id, document_id, supplier_id, Jsonb(json.loads(json.dumps(fields, default=str))),
                          EXTRACTOR_VERSION, Jsonb(json.loads(json.dumps(extraction, default=str))), invoice["missing_fields"], kind))
        f = extraction["fields"] if extraction else {}
        title = " ".join(str(x) for x in (f.get("supplier_name"), f.get("invoice_number")) if x) or name
        case_id = cases.open_case(conn, ctx.p.tenant_id, document_id, sha, klass, title, supplier_id,
                                  f.get("total"), f.get("currency"), ctx.p.principal, "human" if ctx.p.human else ctx.p.kind)
    return {"status": "ingested", "document_id": document_id, "filename": name, "sha256": sha, "doc_type": cls["doc_type"],
            "doc_type_confidence": cls["confidence"], "pages": doc.page_count, "ocr_pages": doc.ocr_pages,
            "chunks": len(pieces), "supplier_id": supplier_id, "contract_id": contract_id, "invoice": invoice,
            "case_id": case_id, "case_class": klass}


def _summary(row: dict) -> dict:
    return {"document_id": row["document_id"], "case_id": cases.case_id_for(row["sha256"]), "filename": row["filename"], "doc_type": row["doc_type"],
            "received_at": row["received_at"].isoformat(),
            "message": f"Identical file already received on {row['received_at']:%Y-%m-%d} as {row['document_id']} "
                       f"('{row['filename']}'). It is not a new document: do not process or pay it again."}
