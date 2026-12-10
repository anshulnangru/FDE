"""Language-model access for the agents. The model reads, plans, drafts and recommends; it never decides money or
overrides a check (agents validate every output against the evidence they were given, and a person acts).

LLM_PROVIDER (in .env):
  none   default. No model: agents return cited facts only (tests use this).
  cloud  the model tiers in config/ai.yaml: "big" (orchestrator) and "small" (worker agents), each a fallback chain
         of cloud models. Keys by name from .env. Nothing runs locally.
"""

import os
import re
from dataclasses import dataclass


class LlmUnavailable(Exception):
    """No provider configured, or every model in the tier failed: callers fall back to deterministic output."""


@dataclass
class Reply:
    text: str
    tokens_in: int
    tokens_out: int
    cost_usd: float
    provider: str
    model: str


class NoProvider:
    name, model = "none", None

    def complete(self, system: str, user: str, max_tokens: int = 1500, timeout: float = 60) -> Reply:
        raise LlmUnavailable("no language model is configured (LLM_PROVIDER=none)")


class CloudProvider:
    """One tier of config/ai.yaml: the first model in the chain that answers."""

    def __init__(self, tier: str):
        import ai

        self.tier, self.name = tier, f"cloud:{tier}"
        self.model = ai.config()["tiers"][tier][0]["model"]

    def complete(self, system: str, user: str, max_tokens: int = 1500, timeout: float = 60) -> Reply:
        import ai

        try:
            text, meta = ai.chat(self.tier, system, user, max_tokens=max_tokens, timeout=timeout)
        except ai.Unavailable as e:
            raise LlmUnavailable(str(e)) from None
        return Reply(text, meta["tokens_in"], meta["tokens_out"], 0.0, meta["provider"], meta["model"])  # free tiers


def make_provider(tier: str = "big"):
    """The configured provider for a tier. Environment variables win over .env (tests and containers override)."""
    from settings import Settings

    try:
        kind = Settings().llm_provider.lower()
    except Exception:  # noqa: BLE001 - no usable settings: environment only
        kind = os.environ.get("LLM_PROVIDER", "none").lower()
    return CloudProvider(tier) if kind == "cloud" else NoProvider()


# Model text that claims a sign-off is never shown: only people approve (pre-audit narrative, assistant answers).
CLAIMS = re.compile(r"\b(approved|safe to pay|genuine|authentic|ready to pay)\b", re.I)
