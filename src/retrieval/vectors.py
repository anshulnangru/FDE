"""Where chunk vectors live. Either way chunk_embedding records which chunk was embedded with which model (so new
chunks are found by a plain query); the vector itself is in that row (pgvector) or in Pinecone.

Tenant isolation: pgvector rows are under RLS like every tenant table. In Pinecone each tenant is its own namespace,
taken from the transaction's app.tenant (set by tenant_tx), never from a request; hits are then joined to chunk under
RLS, so a wrong namespace could still not show another tenant's text."""

import httpx

from retrieval.embeddings import EmbeddingUnavailable, literal

PG_QUERY = """
select e.document_id, e.chunk_no, row_number() over (order by e.embedding <=> %(v)s::vector, e.document_id, e.chunk_no) as r
from chunk_embedding e where e.model = %(m)s and e.dim = %(dim)s and e.embedding is not null
order by r limit %(n)s"""
LEDGER = ("insert into chunk_embedding (tenant_id, document_id, chunk_no, model, dim, embedding) "
          "values (%s,%s,%s,%s,%s,%s::vector) on conflict do nothing")


def _tenant(conn) -> str:
    t = conn.execute("select current_setting('app.tenant', true) as t").fetchone()["t"]
    if not t:
        raise RuntimeError("no tenant on this connection (use tenant_tx)")
    return t


class PgVectors:
    def add(self, conn, rows, model, vectors):
        with conn.cursor() as cur:
            cur.executemany(LEDGER, [(r["tenant_id"], r["document_id"], r["chunk_no"], model, len(v), literal(v))
                                     for r, v in zip(rows, vectors, strict=True)])

    def query(self, conn, model, v, n) -> list[dict]:
        return [dict(r) for r in conn.execute(PG_QUERY, {"v": literal(v), "m": model, "dim": len(v), "n": n}).fetchall()]


class PineconeVectors:
    def __init__(self, host: str, key: str, timeout: float = 15):
        self.host, self.key, self.timeout = host.rstrip("/"), key, timeout

    def _post(self, path, body):
        try:
            r = httpx.post(self.host + path, json=body, timeout=self.timeout,
                           headers={"Api-Key": self.key, "X-Pinecone-API-Version": "2025-04"})
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError) as e:
            raise EmbeddingUnavailable(f"vector database failed: {type(e).__name__}") from None

    def add(self, conn, rows, model, vectors):
        ns = _tenant(conn)
        assert all(r["tenant_id"] == ns for r in rows)
        items = [{"id": f"{r['document_id']}#{r['chunk_no']}#{model}", "values": v,
                  "metadata": {"document_id": r["document_id"], "chunk_no": r["chunk_no"], "model": model}}
                 for r, v in zip(rows, vectors, strict=True)]
        for i in range(0, len(items), 100):
            self._post("/vectors/upsert", {"namespace": ns, "vectors": items[i:i + 100]})
        with conn.cursor() as cur:  # ledger row only after Pinecone accepted the vectors
            cur.executemany(LEDGER, [(r["tenant_id"], r["document_id"], r["chunk_no"], model, len(v), None)
                                     for r, v in zip(rows, vectors, strict=True)])

    def query(self, conn, model, v, n) -> list[dict]:
        d = self._post("/query", {"namespace": _tenant(conn), "vector": v, "topK": n, "includeMetadata": True,
                                  "filter": {"model": {"$eq": model}}})
        return [{"document_id": m["metadata"]["document_id"], "chunk_no": int(m["metadata"]["chunk_no"]), "r": i + 1}
                for i, m in enumerate(d.get("matches") or [])]


def make_vectors(settings):
    if settings.vector_store != "pinecone":
        return PgVectors()
    import ai

    c = ai.config()["services"]["vectors"]
    key = ai.key(c["key_env"])
    if not key:
        raise RuntimeError(f"VECTOR_STORE=pinecone needs {c['key_env']} in .env")
    return PineconeVectors(c["host"], key)
