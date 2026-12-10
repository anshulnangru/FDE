"""The service runtime shared by the MCP server and the HTTP API. Every operation runs through `Runtime.call`:
principal -> scope -> rate limit -> tenant transaction -> operation -> audit event. Errors leave as AppError with
one envelope {code, message, retryable, request_id}, whichever front end the call came from."""

import logging
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import psycopg
import yaml

from core.engine import ReferenceUnavailable, Screener
from ingest.errors import IngestError
from ingest.registry import load_plugins
from reference.erp_snapshot import SnapshotErp
from reference.manifest import as_of
from reference.sanctions import LIST as SDN_LIST
from retrieval.base import Retriever, make_retriever
from services.auth import Principal, RateLimiter, args_hash
from services.db import audit, tenant_tx
from settings import Settings

log = logging.getLogger("service")


class AppError(Exception):
    def __init__(self, code: str, message: str, retryable: bool = False, request_id: str | None = None):
        super().__init__(message)
        self.code, self.retryable, self.request_id = code, retryable, request_id

    def envelope(self) -> dict:
        return {"code": self.code, "message": str(self), "retryable": self.retryable, "request_id": self.request_id}


def make_erp(cfg: dict, settings: Settings):
    erp = cfg.get("erp") or {}
    if erp.get("kind") == "wwi_mssql":
        from reference.erp_wwi import WwiErp
        return WwiErp(settings)
    if erp.get("kind") == "snapshot":
        return SnapshotErp(Path(erp["snapshot"]), as_of(settings.reference_manifest, erp["snapshot"]))
    return None  # no ERP: PO checks are held as not performed


def tenant_configs(settings: Settings) -> list[dict]:
    return [yaml.safe_load(p.read_text()) for p in sorted(Path(settings.tenants_dir).glob("*.yaml"))]


def secret_box(settings):
    """Encrypts the credentials of connected tools and company systems with APP_SECRET_KEY."""
    from cryptography.fernet import Fernet

    key = settings.app_secret_key.get_secret_value() if settings.app_secret_key else None
    if not key:
        raise AppError("CONFLICT", "APP_SECRET_KEY is not set in .env, so credentials cannot be stored. Set it and restart.")
    return Fernet(key.encode())


@dataclass
class Services:
    settings: Settings
    retriever: Retriever
    erps: dict = field(default_factory=dict)  # tenant_id -> ERP adapter
    limiter: RateLimiter | None = None
    _sdn: tuple | None = None                  # (sha256, Screener)
    a2a: dict = field(default_factory=dict)   # tenant_id -> external A2A agents (config `a2a_agents`)

    def __post_init__(self):
        self.limiter = self.limiter or RateLimiter(self.settings.rate_limit_per_min)

    @classmethod
    def from_settings(cls, s: Settings, limiter: RateLimiter | None = None) -> "Services":
        import services.pipeline  # noqa: F401 - registers the workflow event handlers
        load_plugins(s.parser_plugins)
        svc = cls(s, make_retriever(s.retriever, s), limiter=limiter)
        for cfg in tenant_configs(s):
            svc.erps[cfg["tenant_id"]] = make_erp(cfg, s)
            svc.a2a[cfg["tenant_id"]] = list(cfg.get("a2a_agents") or [])
        return svc

    def screener(self, conn) -> Screener:
        """OFAC screener from the copy in the app DB, rebuilt only when the loaded list changes."""
        row = conn.execute("select sha256, entries from sanctions_list where list = %s", (SDN_LIST,)).fetchone()
        if row is None or row["entries"] == 0:
            raise ReferenceUnavailable("OFAC SDN list", "not loaded (run load_reference)")
        if self._sdn is None or self._sdn[0] != row["sha256"]:
            names = [r["name"] for r in conn.execute("select name from sanctions_entity where list = %s", (SDN_LIST,))]
            self._sdn = (row["sha256"], Screener(names))
        return self._sdn[1]


@dataclass
class Ctx:
    svc: Services
    p: Principal
    conn: psycopg.Connection | None = None

    @contextmanager
    def tx(self):
        """A new tenant transaction (for operations that must not hold one open while they work, e.g. OCR)."""
        with tenant_tx(self.svc.settings.app_dsn, self.p.tenant_id, self.svc.settings) as conn:
            yield conn

    @property
    def erp(self):
        return self.svc.erps.get(self.p.tenant_id)


class Runtime:
    def __init__(self, svc: Services):
        self.svc = svc

    def call(self, p: Principal | None, scope: str, action: str, fn, args: dict, tx: bool = True) -> dict:
        request_id, t0 = uuid.uuid4().hex[:12], time.perf_counter()
        code = "OK"
        try:
            if p is None:
                raise AppError("FORBIDDEN", "No authenticated principal.")
            if scope not in p.scopes:
                raise AppError("FORBIDDEN", f"Requires scope '{scope}'; token has {sorted(p.scopes)}.")
            if not self.svc.limiter.allow(p.principal):
                raise AppError("RATE_LIMITED", "Too many calls; retry in a few seconds.", retryable=True)
            ctx = Ctx(self.svc, p)
            if tx:
                with ctx.tx() as conn:
                    ctx.conn = conn
                    out = fn(ctx, **args)
            else:
                out = fn(ctx, **args)
            return {"request_id": request_id, **out}
        except AppError as e:
            code, e.request_id = e.code, request_id
            raise
        except IngestError as e:
            code = e.code
            raise AppError(e.code, str(e), False, request_id) from None
        except ReferenceUnavailable as e:
            code = "UPSTREAM_UNAVAILABLE"
            raise AppError(code, f"{e.source} is unavailable: {e.reason}", True, request_id) from None
        except psycopg.OperationalError:
            code = "UPSTREAM_UNAVAILABLE"
            log.exception("database unavailable", extra={"action": action, "request_id": request_id})
            raise AppError(code, "The database is unavailable.", True, request_id) from None
        except Exception:
            code = "INTERNAL"
            log.exception("operation failed", extra={"action": action, "request_id": request_id})
            raise AppError(code, "Internal error.", False, request_id) from None
        finally:
            ms = int((time.perf_counter() - t0) * 1000)
            log.info("call", extra={"action": action, "principal": p and p.principal, "tenant": p and p.tenant_id,
                                    "code": code, "ms": ms, "request_id": request_id})
            if p is not None:  # audit in its own transaction so failed calls are recorded too
                try:
                    with tenant_tx(self.svc.settings.app_dsn, p.tenant_id, self.svc.settings) as conn:
                        audit(conn, p.tenant_id, p.principal, action, code, args_hash(args), ms)
                except psycopg.Error:
                    log.exception("audit write failed", extra={"action": action, "request_id": request_id})
                    raise AppError("INTERNAL", "Audit log unavailable; the call was not completed.", True, request_id) from None
