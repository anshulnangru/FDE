"""Embeddings for vector search: the cloud model in config/ai.yaml (services.embeddings, OpenAI-compatible
POST {base}/embeddings). EMBEDDING_PROVIDER=none (default) or a missing key means keyword search only.
Every failure raises EmbeddingUnavailable so callers fall back to keyword search instead of failing the request."""

import httpx

from settings import Settings


class EmbeddingUnavailable(Exception):
    pass


class OpenAICompatibleEmbedder:
    def __init__(self, base_url: str, model: str, api_key: str):
        self.base, self.model, self.key = base_url.rstrip("/"), model, api_key

    def embed(self, texts: list[str], timeout: float = 60) -> list[list[float]]:
        try:
            r = httpx.post(f"{self.base}/embeddings", json={"model": self.model, "input": texts}, timeout=timeout,
                           headers={"Authorization": f"Bearer {self.key}"})
            r.raise_for_status()
            return [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]
        except (httpx.HTTPError, KeyError, ValueError) as e:
            raise EmbeddingUnavailable(f"embeddings API failed: {type(e).__name__}") from None


def make_embedder(s: Settings):
    """The configured embedder, or None (keyword search only)."""
    if s.embedding_provider.lower() == "none":
        return None
    import ai

    e = ai.config()["services"]["embeddings"]
    k = ai.key(e["key_env"])
    return OpenAICompatibleEmbedder(e["base_url"], e["model"], k) if k else None


def literal(v: list[float]) -> str:
    """pgvector text form, sent as a parameter and cast with ::vector (no extra Python package needed)."""
    return "[" + ",".join(f"{x:.7g}" for x in v) + "]"
