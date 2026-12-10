"""Keyword retrieval with Postgres full-text search over page-bounded chunks (tenant-scoped by RLS)."""

from retrieval.base import Passage

SQL = """
select c.document_id, d.filename, c.page, d.doc_type, d.supplier_id, d.contract_id,
       ts_rank(c.tsv, q) as score, ts_headline('english', c.text, q, 'MaxWords=40,MinWords=15') as snippet
from chunk c join document d using (tenant_id, document_id), websearch_to_tsquery('english', %(q)s) q
where c.tsv @@ q and (%(t)s::text is null or d.doc_type = %(t)s) and (%(s)s::text is null or d.supplier_id = %(s)s)
order by score desc, d.filename, c.page, c.chunk_no
limit %(k)s"""


class KeywordRetriever:
    name = "keyword"

    def search(self, conn, query, k, doc_type=None, supplier_id=None):
        rows = conn.execute(SQL, {"q": query, "t": doc_type, "s": supplier_id, "k": k}).fetchall()
        return [Passage(r["document_id"], r["filename"], r["page"], r["doc_type"], r["snippet"], round(float(r["score"]), 4),
                        r["supplier_id"], r["contract_id"]) for r in rows]
