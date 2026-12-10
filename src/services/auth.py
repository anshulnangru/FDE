"""Who is calling. The tenant always comes from here, never from tool or API arguments.

HTTP: the SDK's bearer middleware calls DbTokenVerifier; tools read the result with get_access_token().
stdio / in-process: the server is started with one fixed principal (resolved from a token at startup).
"""

import hashlib
import json
import threading
import time
from dataclasses import dataclass

import psycopg
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    principal: str
    role: str
    scopes: frozenset[str]
    kind: str = "agent"              # human (signed-in person) | agent | service; sign-off needs "human"
    display: str | None = None
    department: str | None = None

    @property
    def human(self) -> bool:
        return self.kind == "human"


def resolve(dsn: str, token: str) -> Principal | None:
    if not token or len(token) > 200:
        return None
    digest = hashlib.sha256(token.encode()).hexdigest()
    with psycopg.connect(dsn, connect_timeout=5) as conn:
        row = conn.execute("select tenant_id, principal, role, scopes from resolve_token(%s)", (digest,)).fetchone()
    # A token is never a person: even a token issued for an approver role cannot sign off (kind != human).
    return Principal(row[0], row[1], row[2], frozenset(row[3]), "service" if row[2] == "service" else "agent") if row else None


class DbTokenVerifier:
    def __init__(self, dsn: str):
        self.dsn = dsn

    async def verify_token(self, token: str) -> AccessToken | None:
        import anyio

        p = await anyio.to_thread.run_sync(resolve, self.dsn, token)
        if p is None:
            return None
        return AccessToken(token=token, client_id=p.principal, scopes=sorted(p.scopes), subject=p.principal,
                           claims={"tenant_id": p.tenant_id, "role": p.role})


def current(local: Principal | None) -> Principal | None:
    tok = get_access_token()
    if tok is not None and tok.claims:
        return Principal(tok.claims["tenant_id"], tok.client_id, tok.claims["role"], frozenset(tok.scopes))
    return local


class RateLimiter:
    """Token bucket per principal. shortcut: in-process memory, move to Redis/Postgres when running >1 replica."""

    def __init__(self, per_minute: float, capacity: float | None = None):
        self.rate, self.capacity = per_minute / 60.0, float(capacity or per_minute)
        self.buckets: dict[str, tuple[float, float]] = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self.lock:
            tokens, last = self.buckets.get(key, (self.capacity, now))
            tokens = min(self.capacity, tokens + (now - last) * self.rate)
            ok = tokens >= 1
            self.buckets[key] = (tokens - 1 if ok else tokens, now)
            return ok


def args_hash(args: dict) -> str:
    def enc(v):  # file contents are hashed, not embedded
        return hashlib.sha256(v).hexdigest() if isinstance(v, bytes) else str(v)
    return hashlib.sha256(json.dumps(args, sort_keys=True, default=enc).encode()).hexdigest()
