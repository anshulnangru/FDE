"""Hybrid retrieval: keyword (Postgres full-text) and vector (pgvector or Pinecone, retrieval/vectors.py) candidates fused with reciprocal rank fusion.

- Tenant isolation is RLS on chunk, chunk_embedding and document (same as keyword search).
- Freshness: a contract superseded by a newer version (same contract_id, received later) is never returned, so an
  outdated term cannot be quoted. Live business data (POs, payments, master data) is never retrieved from here:
  agents read it from the database through tools.
- No embedder configured, or the embedder fails: keyword candidates only (same ranking as the keyword retriever).
"""

import logging

from retrieval.base import Passage
from retrieval.embeddings import EmbeddingUnavailable
from retrieval.vectors import PgVectors

log = logging.getLogger("retrieval")
RRF_K, CANDIDATES = 60, 50

KEYWORD = """
select c.document_id, c.chunk_no, row_number() over (order by ts_rank(c.tsv, q) desc, c.document_id, c.chunk_no) as r
from chunk c, websearch_to_tsquery('english', %(q)s) q where c.tsv @@ q
order by r limit %(n)s"""

FUSE = """
with hits(document_id, chunk_no, r) as (select * from jsonb_to_recordset(%(hits)s::jsonb) as h(document_id text, chunk_no int, r int)),
fused as (select document_id, chunk_no, sum(1.0 / (%(rrf)s + r)) as score from hits group by 1, 2)
select c.document_id, d.filename, c.page, d.doc_type, d.supplier_id, d.contract_id, f.score,
       left(c.text, 320) as snippet
from fused f join chunk c using (document_id, chunk_no) join document d on d.tenant_id = c.tenant_id and d.document_id = c.document_id
where (%(t)s::text is null or d.doc_type = %(t)s) and (%(s)s::text is null or d.supplier_id = %(s)s)
  and not (d.contract_id is not null and exists (
        select 1 from document n where n.tenant_id = d.tenant_id and n.contract_id = d.contract_id and n.received_at > d.received_at))
order by f.score desc, d.filename, c.page, c.chunk_no
limit %(k)s"""


class HybridRetriever:
    name = "hybrid"

    def __init__(self, embedder=None, vectors=None):
        self.embedder, self.vectors = embedder, vectors or PgVectors()
        self.model = getattr(embedder, "model", None)

    def search(self, conn, query, k, doc_type=None, supplier_id=None):
        import json

        hits = [dict(r) for r in conn.execute(KEYWORD, {"q": query, "n": CANDIDATES}).fetchall()]
        if self.embedder is not None:
            try:
                v = self.embedder.embed([query])[0]
                hits += self.vectors.query(conn, self.model, v, CANDIDATES)
            except EmbeddingUnavailable as e:
                log.warning("vector search skipped: %s", e)
        if not hits:
            return []
        rows = conn.execute(FUSE, {"hits": json.dumps(hits), "rrf": RRF_K, "t": doc_type, "s": supplier_id, "k": k}).fetchall()
        return [Passage(r["document_id"], r["filename"], r["page"], r["doc_type"], r["snippet"], round(float(r["score"]), 5),
                        r["supplier_id"], r["contract_id"]) for r in rows]


def embed_pending(conn, embedder, limit: int = 64, vectors=None) -> int:
    """Embed chunks of this tenant that have no embedding for the configured model yet. Returns how many were added.
    Called by the scheduler (python -m jobs) so new and changed documents become vector-searchable within minutes."""
    rows = conn.execute("select c.tenant_id, c.document_id, c.chunk_no, c.text from chunk c where not exists (select 1 from "
                        "chunk_embedding e where e.tenant_id = c.tenant_id and e.document_id = c.document_id and "
                        "e.chunk_no = c.chunk_no and e.model = %s) order by c.document_id, c.chunk_no limit %s",
                        (embedder.model, limit)).fetchall()
    if not rows:
        return 0
    embedded = embedder.embed([r["text"][:4000] for r in rows])
    (vectors or PgVectors()).add(conn, rows, embedder.model, embedded)
    return len(rows)
