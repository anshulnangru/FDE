"""Retriever interface. The MCP tools and API depend only on this; the keyword implementation can be swapped
for (or combined with) semantic search later without changing their contracts."""

from dataclasses import asdict, dataclass
from typing import Protocol


@dataclass(frozen=True)
class Passage:
    document_id: str
    filename: str
    page: int
    doc_type: str
    snippet: str
    score: float
    supplier_id: str | None = None
    contract_id: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


class Retriever(Protocol):
    def search(self, conn, query: str, k: int, doc_type: str | None = None,
               supplier_id: str | None = None) -> list[Passage]: ...


def make_retriever(name: str, settings) -> Retriever:
    from retrieval.hybrid import HybridRetriever
    from retrieval.keyword import KeywordRetriever

    if name == "keyword":
        return KeywordRetriever()
    if name == "hybrid":
        from retrieval.embeddings import make_embedder
        from retrieval.vectors import make_vectors
        return HybridRetriever(make_embedder(settings), make_vectors(settings))
    raise ValueError(f"unknown retriever {name!r} (available: ['hybrid', 'keyword'])")
