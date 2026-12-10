"""HTTP API: thin wrappers over the same service layer as the MCP server (same tokens, scopes, tenant isolation,
audit and error envelope). Run: uv run python -m api.app  (or: uvicorn api.app:create_app --factory)

Authorization: Bearer <token> on every /v1 route. /health needs no token and returns no tenant data."""

import argparse
import logging
from datetime import date, datetime
from typing import Annotated, Literal

import psycopg
import uvicorn
from fastapi import Depends, FastAPI, Path, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from ingest.errors import CODES as INGEST_CODES
from ingest.registry import parsers
from logs import setup_logging
from services import ingest as ingest_svc
from services import queries as q
from services import cases as cases_svc
from services import people
from services import work
from services.auth import Principal, RateLimiter, resolve
from reference.sanctions import LIST as SDN_LIST
from services.db import connect
from services.runtime import AppError, Runtime, Services
from settings import Settings

VERSION = "0.3.0"
SESSION_COOKIE = "ia_session"
log = logging.getLogger("api")
METRICS: "Counter[str]" = __import__("collections").Counter()
STATUS = {"NOT_FOUND": 404, "FORBIDDEN": 403, "UNAUTHENTICATED": 401, "VALIDATION_ERROR": 422, "RATE_LIMITED": 429,
          "UPSTREAM_UNAVAILABLE": 503, "CONFLICT": 409, "INTERNAL": 500, **INGEST_CODES}
Id = Annotated[str, Path(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")]
OptId = Annotated[str | None, Query(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")]
DocType = Literal["invoice", "credit_note", "quote", "statement", "contract", "other"]


class ScreenRequest(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(min_length=2, max_length=200)


class DemoRequest(BaseModel):
    model_config = {"extra": "forbid"}
    user: str = Field(min_length=1, max_length=41)


class LoginRequest(BaseModel):
    model_config = {"extra": "forbid"}
    tenant: str = Field(min_length=1, max_length=40)
    user: str = Field(min_length=1, max_length=41)
    password: str = Field(min_length=1, max_length=200)


class ActionRequest(BaseModel):
    model_config = {"extra": "forbid"}
    action: str = Field(min_length=2, max_length=40, pattern=r"^[a-z_]+$")
    reason: str | None = Field(default=None, max_length=1000)
    version: int | None = None
    data: dict = Field(default_factory=dict)


class AssignRequest(BaseModel):
    model_config = {"extra": "forbid"}
    user_id: str | None = Field(default=None, max_length=41)
    version: int | None = None


class UserCreate(BaseModel):
    model_config = {"extra": "forbid"}
    user_id: str = Field(min_length=2, max_length=41)
    display_name: str = Field(min_length=1, max_length=100)
    role: str
    password: str = Field(min_length=1, max_length=200)
    department: str | None = Field(default=None, max_length=40)


class UserUpdate(BaseModel):
    model_config = {"extra": "forbid"}
    role: str | None = None
    active: bool | None = None
    password: str | None = Field(default=None, max_length=200)
    department: str | None = Field(default=None, max_length=40)


class ConversationRequest(BaseModel):
    model_config = {"extra": "forbid"}
    title: str | None = Field(default=None, max_length=120)


class MessageRequest(BaseModel):
    model_config = {"extra": "forbid"}
    text: str = Field(min_length=2, max_length=2000)


ConvId = Annotated[str, Path(pattern=r"^conv-[0-9a-f]{12}$")]


class ChatRequest(BaseModel):
    model_config = {"extra": "forbid"}
    question: str = Field(min_length=2, max_length=1000)
    case_id: str | None = Field(default=None, max_length=64, pattern=r"^[A-Za-z0-9_.:-]+$")


class ConnectorSave(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(min_length=2, max_length=100)
    kind: Literal["mcp", "http"]
    base_url: str = Field(min_length=8, max_length=300)
    secret: str | None = Field(default=None, max_length=2000)
    timeout_s: float = Field(default=10, ge=1, le=60)


class ConnectorConfig(BaseModel):
    model_config = {"extra": "forbid"}
    allowed_tools: list[str] = Field(default_factory=list, max_length=100)
    mapping: dict[str, dict[str, str]] = Field(default_factory=dict)
    access: Literal["read", "write"] = "read"
    steps: list[dict] = Field(default_factory=list, max_length=50)
    enabled: bool = False


class ToolCallRequest(BaseModel):
    model_config = {"extra": "forbid"}
    tool: str = Field(min_length=1, max_length=64)
    case_id: str | None = Field(default=None, max_length=64)


class Decision(BaseModel):
    model_config = {"extra": "forbid"}
    approve: bool


class ContactSave(BaseModel):
    model_config = {"extra": "forbid"}
    name: str = Field(min_length=1, max_length=200)
    supplier_id: str | None = Field(default=None, max_length=64)
    email: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=50)
    title: str | None = Field(default=None, max_length=100)


class SourceSave(BaseModel):
    model_config = {"extra": "forbid"}
    kind: Literal["odoo", "zoho_books"]
    name: str = Field(min_length=2, max_length=100)
    url: str | None = Field(default=None, max_length=300)              # Odoo: https://<company>.odoo.com
    database: str | None = Field(default=None, max_length=100)         # Odoo
    username: str | None = Field(default=None, max_length=200)         # Odoo login (e-mail)
    organization_id: str | None = Field(default=None, max_length=40, pattern=r"^[0-9]+$")  # Zoho Books
    region: str | None = Field(default=None, max_length=10)            # Zoho: com, in, eu, ...
    secret: dict[str, str] | None = None                               # never returned
    enabled: bool = True


class ImportCommit(BaseModel):
    model_config = {"extra": "forbid"}
    resolutions: dict[str, Literal["file", "keep"]] = Field(default_factory=dict)


class ReadRequest(BaseModel):
    model_config = {"extra": "forbid"}
    ids: list[int] = Field(max_length=500)


def create_app(svc: Services | None = None) -> FastAPI:
    svc = svc or Services.from_settings(Settings())
    rt, s = Runtime(svc), svc.settings
    max_bytes = int(s.max_upload_mb * 2**20)
    app = FastAPI(title="Invoice Assurance API", version=VERSION, max_body_size=max_bytes + 2**20)
    bearer = HTTPBearer(auto_error=False)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        r = await call_next(request)
        r.headers.update({"X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY",
                          "Referrer-Policy": "no-referrer", "Cache-Control": r.headers.get("Cache-Control", "no-store"),
                          "Content-Security-Policy": "default-src 'self'; img-src 'self' blob: data:; media-src 'self' blob:; "
                                                     "object-src 'none'; frame-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'",
                          "Permissions-Policy": "camera=(), microphone=(), geolocation=()"})
        METRICS[f'http_requests_total{{status="{r.status_code // 100}xx"}}'] += 1
        return r

    def principal(request: Request, cred: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]) -> Principal:
        """Bearer token (agents, services, integrations) or a signed-in person's session cookie. Cookie requests
        that change anything must carry the session's CSRF token in X-CSRF-Token."""
        if cred:
            p = resolve(s.app_dsn, cred.credentials)
        elif (tok := request.cookies.get(SESSION_COOKIE)):
            p = people.resolve_session(s, tok, request.headers.get("x-csrf-token"),
                                       needs_csrf=request.method not in ("GET", "HEAD", "OPTIONS"))
        else:
            p = None
        if p is None:
            raise AppError("UNAUTHENTICATED", "Sign in, or send a valid bearer token.")
        return p

    Who = Annotated[Principal, Depends(principal)]

    def run(p: Principal, scope: str, action: str, fn, /, tx: bool = True, **args) -> dict:
        return rt.call(p, scope, action, fn, args, tx=tx)

    @app.exception_handler(AppError)
    def app_error(request: Request, e: AppError):
        headers = {"WWW-Authenticate": "Bearer"} if e.code == "UNAUTHENTICATED" else None
        return JSONResponse(e.envelope(), status_code=STATUS.get(e.code, 500), headers=headers)

    @app.exception_handler(RequestValidationError)
    def validation_error(request: Request, e: RequestValidationError):
        msg = "; ".join(f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in e.errors())
        return JSONResponse(AppError("VALIDATION_ERROR", msg).envelope(), status_code=422)

    @app.get("/metrics", include_in_schema=False)
    def metrics() -> Response:
        """Prometheus text format: this process's request counts by status class. No database access and no tenant data
        (per-tenant queue and case counts are on the signed-in dashboard)."""
        lines = [f"invoice_assurance_{k} {v}" for k, v in sorted(METRICS.items())]
        return Response("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")

    # ---------------- people ----------------
    def start_session(response: Response, out: dict) -> None:
        response.set_cookie(SESSION_COOKIE, out.pop("session"), httponly=True, samesite="strict", secure=s.cookie_secure,
                            max_age=out["expires_in"], path="/")

    @app.post("/v1/session")
    def sign_in(body: LoginRequest, request: Request, response: Response) -> dict:
        key = f"login:{request.client.host if request.client else '-'}:{body.tenant}:{body.user}"
        if not svc.limiter.allow(key):
            raise AppError("RATE_LIMITED", "Too many sign-in attempts; wait a minute.", retryable=True)
        out = people.login(s, body.tenant, body.user, body.password)
        start_session(response, out)
        return out

    # ---------------- public demo: no password, one company, limited per visitor ----------------
    DEMO_LIMITS = {"session": (30, 600), "upload": (10, 150), "ask": (30, 400)}  # per visitor per hour, all visitors per hour
    demo_lim = {k: (RateLimiter(a / 60, a), RateLimiter(b / 60, b)) for k, (a, b) in DEMO_LIMITS.items()}

    def visitor(request: Request) -> str:
        # shortcut: Vercel sets these to the browser's address; a caller that skips Vercel can fake them, so the
        # all-visitors cap above is the real ceiling
        h = request.headers
        return (h.get("x-vercel-forwarded-for") or h.get("x-real-ip") or (request.client.host if request.client else "-")).split(",")[0].strip()

    def demo_limit(tenant: str | None, request: Request, kind: str) -> None:
        if not s.demo_tenant or tenant != s.demo_tenant:
            return
        one, everyone = demo_lim[kind]
        if not (one.allow(visitor(request)) and everyone.allow("all")):
            raise AppError("RATE_LIMITED", "The public demo allows a limited number of these each hour. Try again later.", retryable=True)

    @app.get("/v1/demo")
    def demo_info() -> dict:
        """Whether the public demo is on, and the people a visitor can be (no token needed)."""
        return people.demo_people(s)

    @app.post("/v1/demo/session")
    def demo_sign_in(body: DemoRequest, request: Request, response: Response) -> dict:
        demo_limit(s.demo_tenant, request, "session")
        out = people.demo_login(s, body.user)
        start_session(response, out)
        return out | {"demo": True}

    @app.delete("/v1/session")
    def sign_out(p: Who, request: Request, response: Response) -> dict:
        out = run(p, "read", "sign_out", people.logout, token=request.cookies.get(SESSION_COOKIE, ""))
        response.delete_cookie(SESSION_COOKIE, path="/")
        return out

    @app.get("/v1/me")
    def me(p: Who) -> dict:
        return run(p, "read", "me", people.me)

    @app.get("/v1/users")
    def users(p: Who) -> dict:
        return run(p, "admin", "users_list", people.list_users)

    @app.post("/v1/users", status_code=201)
    def user_create(p: Who, body: UserCreate) -> dict:
        return run(p, "admin", "user_create", people.create_user, **body.model_dump())

    @app.patch("/v1/users/{user_id}")
    def user_update(p: Who, user_id: Id, body: UserUpdate) -> dict:
        return run(p, "admin", "user_update", people.update_user, user_id=user_id, **body.model_dump(exclude_none=True))

    @app.get("/v1/admin-requests")
    def admin_requests(p: Who) -> dict:
        return run(p, "admin", "admin_requests", people.list_admin_requests)

    @app.post("/v1/admin-requests/{request_id}/decision")
    def admin_request_decide(p: Who, request_id: int, body: Decision) -> dict:
        return run(p, "admin", "admin_request_decision", people.decide_admin_request, request_id=request_id, approve=body.approve)

    @app.get("/v1/supplier-changes")
    def supplier_changes(p: Who) -> dict:
        from services import excel as excel_svc
        return run(p, "read", "supplier_changes", excel_svc.pending_supplier_changes)

    @app.post("/v1/supplier-changes/{change_id}/decision")
    def supplier_change_decide(p: Who, change_id: int, body: Decision) -> dict:
        from services import excel as excel_svc
        return run(p, "read", "supplier_change_decision", excel_svc.approve_supplier_change, change_id=change_id, approve=body.approve)

    # ---------------- cases, tasks, payments ----------------
    @app.get("/v1/workflows")
    def workflows(p: Who) -> dict:
        from workflow.definitions import DEPARTMENTS, WORKFLOWS
        return {"departments": DEPARTMENTS, "workflows": {n: {"title": w.title, "department": w.department, "states": w.states,
                "terminal": sorted(w.terminal), "sla_hours": w.sla_hours, "required_checks": list(w.required_checks),
                "exit_conditions": w.exit_conditions,
                "transitions": [{"action": t.action, "from": list(t.src), "to": t.dst, "by": t.by, "reason": t.reason,
                                 "guards": list(t.guards), "label": t.label} for t in w.transitions]} for n, w in WORKFLOWS.items()}}

    @app.get("/v1/cases")
    def cases(p: Who, state: OptId = None, workflow: OptId = None, department: OptId = None,
              q_: Annotated[str | None, Query(alias="q", max_length=100)] = None, mine: bool = False, open_only: bool = False,
              limit: Annotated[int, Query(ge=1, le=200)] = 50, offset: Annotated[int, Query(ge=0)] = 0) -> dict:
        return run(p, "read", "cases_list", work.list_cases, state=state, workflow=workflow, department=department, q=q_,
                   mine=mine, open_only=open_only, limit=limit, offset=offset)

    @app.get("/v1/cases/{case_id}")
    def case(p: Who, case_id: Id) -> dict:
        return run(p, "read", "case_get", work.get_case, case_id=case_id)

    @app.post("/v1/cases/{case_id}/actions")
    def case_action(p: Who, case_id: Id, body: ActionRequest) -> dict:
        """Take a workflow action. The declared workflow, the caller's role and the separation-of-duties rules decide."""
        return run(p, "read", f"case_{body.action}", cases_svc.act, case_id=case_id, action=body.action, reason=body.reason,
                   version=body.version, data=body.data)

    @app.post("/v1/cases/{case_id}/assign")
    def case_assign(p: Who, case_id: Id, body: AssignRequest) -> dict:
        return run(p, "read", "case_assign", cases_svc.assign, case_id=case_id, user_id=body.user_id, version=body.version)

    @app.get("/v1/tasks")
    def tasks(p: Who, department: OptId = None, status: Literal["open", "done", "cancelled"] = "open", mine: bool = False) -> dict:
        return run(p, "read", "tasks_list", work.list_tasks, department=department, status=status, mine=mine)

    @app.get("/v1/payments")
    def payments(p: Who, status: Literal["queued", "released", "rejected", "cancelled"] = "queued") -> dict:
        return run(p, "read", "payments_list", work.payment_queue, status=status)

    @app.get("/v1/notifications")
    def notes(p: Who, unread_only: bool = True) -> dict:
        return run(p, "read", "notifications_list", work.notifications, unread_only=unread_only)

    @app.post("/v1/notifications/read")
    def notes_read(p: Who, body: ReadRequest) -> dict:
        return run(p, "read", "notifications_read", work.mark_read, ids=body.ids)

    @app.get("/v1/dashboard")
    def dashboard(p: Who) -> dict:
        return run(p, "read", "dashboard", work.dashboard)

    @app.get("/v1/reports/{kind}")
    def report(p: Who, kind: Literal["cases", "exceptions", "payments", "approvals", "ageing"],
               format: Literal["json", "xlsx"] = "json") -> Response:
        out = run(p, "report", f"report_{kind}", work.report, kind=kind)
        if format == "xlsx":
            from services.excel import to_xlsx
            return Response(to_xlsx(kind, out["rows"]), headers={"Content-Disposition": f'attachment; filename="{kind}.xlsx"'},
                            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        return JSONResponse(out)

    @app.post("/v1/chat")
    def chat(p: Who, body: ChatRequest) -> dict:
        """Ask the assistant. It reads only what you may read and cites every answer; it cannot change anything."""
        from agents import chat as chat_agent
        return run(p, "read", "assistant_ask", chat_agent.ask, question=body.question, case_id=body.case_id)

    # ---------------- assistant: orchestrator + specialist agents (A2A at /a2a/...) ----------------
    from agents import a2a as a2a_svc
    from agents import orchestrator as orch
    from agents.llm import make_provider

    a2a_svc.mount(app, svc, rt)

    @app.get("/v1/assistant/agents")
    def assistant_agents(p: Who) -> dict:
        """The agents behind the assistant (orchestrator, specialists with their tools, external A2A agents)."""
        return run(p, "read", "assistant_agents", lambda ctx: {
            "agents": a2a_svc.card_summaries(svc, ctx.p.tenant_id), "provider": make_provider().name,
            "retriever": svc.retriever.name, "embeddings": getattr(svc.retriever, "model", None)}, tx=False)

    @app.get("/v1/assistant/conversations")
    def assistant_conversations(p: Who) -> dict:
        return run(p, "read", "assistant_conversations", orch.list_conversations)

    @app.post("/v1/assistant/conversations")
    def assistant_new_conversation(p: Who, body: ConversationRequest) -> dict:
        return run(p, "read", "assistant_new_conversation", orch.create_conversation, title=body.title)

    @app.get("/v1/assistant/conversations/{conversation_id}")
    def assistant_conversation(p: Who, conversation_id: ConvId) -> dict:
        return run(p, "read", "assistant_conversation", orch.get_conversation, conversation_id=conversation_id)

    @app.post("/v1/assistant/conversations/{conversation_id}/messages")
    def assistant_message(p: Who, conversation_id: ConvId, body: MessageRequest, request: Request) -> dict:
        """Ask in a conversation; the reply is stored with its citations, agents and tool calls."""
        demo_limit(p.tenant_id, request, "ask")
        return run(p, "read", "assistant_message", orch.send, conversation_id=conversation_id, text=body.text)

    @app.post("/v1/assistant/conversations/{conversation_id}/stream")
    def assistant_stream(p: Who, conversation_id: ConvId, body: MessageRequest, request: Request) -> StreamingResponse:
        """Same as /messages, as Server-Sent Events: route, agent_start, agent_done, composing, then done (or error)."""
        demo_limit(p.tenant_id, request, "ask")
        import json as _json
        import queue
        import threading

        events: "queue.Queue[dict | None]" = queue.Queue()

        def work_() -> None:
            try:
                events.put({"type": "done", **run(p, "read", "assistant_message", orch.send, conversation_id=conversation_id,
                                                   text=body.text, emit=events.put)})
            except AppError as e:
                events.put({"type": "error", **e.envelope()})
            finally:
                events.put(None)

        threading.Thread(target=work_, daemon=True).start()

        def stream():
            while (ev := events.get()) is not None:
                yield f"data: {_json.dumps(ev, default=str)}\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream", headers={"X-Accel-Buffering": "no"})

    # ---------------- customer tools ("Add your tool"; admin) ----------------
    from integrations import connectors as conn_svc
    from integrations import crm as crm_svc
    from services import excel as excel_svc

    @app.get("/v1/connectors")
    def connectors(p: Who) -> dict:
        return run(p, "admin", "connectors_list", conn_svc.list_connectors)

    @app.put("/v1/connectors/{connector_id}")
    def connector_save(p: Who, connector_id: Id, body: ConnectorSave) -> dict:
        return run(p, "admin", "connector_save", conn_svc.save, connector_id=connector_id, **body.model_dump())

    @app.post("/v1/connectors/{connector_id}/test")
    def connector_test(p: Who, connector_id: Id) -> dict:
        return run(p, "admin", "connector_test", conn_svc.test_connection, connector_id=connector_id)

    @app.post("/v1/connectors/{connector_id}/config")
    def connector_config(p: Who, connector_id: Id, body: ConnectorConfig) -> dict:
        return run(p, "admin", "connector_config", conn_svc.configure, connector_id=connector_id, **body.model_dump())

    @app.delete("/v1/connectors/{connector_id}")
    def connector_delete(p: Who, connector_id: Id) -> dict:
        return run(p, "admin", "connector_delete", conn_svc.delete, connector_id=connector_id)

    @app.post("/v1/connectors/{connector_id}/call")
    def connector_call(p: Who, connector_id: Id, body: ToolCallRequest) -> dict:
        return run(p, "write", "connector_call", conn_svc.request_call, connector_id=connector_id, tool=body.tool, case_id=body.case_id)

    @app.post("/v1/connector-calls/{call_id}/decision")
    def connector_decide(p: Who, call_id: int, body: Decision) -> dict:
        return run(p, "read", "connector_call_decision", conn_svc.approve_call, call_id=call_id, approve=body.approve)

    # ---------------- a company's own systems as data sources (admin; read-only pull into import previews) ----------------
    from services import sources as src_svc

    @app.get("/v1/sources")
    def sources(p: Who) -> dict:
        return run(p, "admin", "sources_list", src_svc.list_sources)

    @app.put("/v1/sources/{source_id}")
    def source_save(p: Who, source_id: Id, body: SourceSave) -> dict:
        return run(p, "admin", "source_save", src_svc.save, source_id=source_id, **body.model_dump())

    @app.post("/v1/sources/{source_id}/test")
    def source_test(p: Who, source_id: Id) -> dict:
        return run(p, "admin", "source_test", src_svc.test_connection, source_id=source_id)

    @app.post("/v1/sources/{source_id}/sync")
    def source_sync(p: Who, source_id: Id) -> dict:
        return run(p, "admin", "source_sync", src_svc.sync, source_id=source_id)

    @app.delete("/v1/sources/{source_id}")
    def source_delete(p: Who, source_id: Id) -> dict:
        return run(p, "admin", "source_delete", src_svc.delete, source_id=source_id)

    @app.get("/v1/imports/{batch_id}")
    def import_get(p: Who, batch_id: Id) -> dict:
        return run(p, "admin", "import_get", src_svc.preview, batch_id=batch_id)

    # ---------------- CRM records, sync, Excel ----------------
    @app.get("/v1/crm/suppliers")
    def crm_suppliers(p: Who, q_: Annotated[str | None, Query(alias="q", max_length=100)] = None) -> dict:
        return run(p, "read", "crm_suppliers", crm_svc.suppliers, q=q_)

    @app.get("/v1/crm/suppliers/{supplier_id}")
    def crm_supplier(p: Who, supplier_id: Id) -> dict:
        return run(p, "read", "crm_supplier", crm_svc.supplier_detail, supplier_id=supplier_id)

    @app.put("/v1/crm/contacts/{contact_id}")
    def crm_contact(p: Who, contact_id: Id, body: ContactSave) -> dict:
        return run(p, "write", "crm_contact_save", crm_svc.save_contact, contact_id=contact_id, **body.model_dump())

    @app.post("/v1/crm/sync")
    def crm_sync(p: Who) -> dict:
        return run(p, "admin", "crm_sync", crm_svc.sync)

    @app.get("/v1/excel/{entity}")
    def excel_export(p: Who, entity: Literal["suppliers", "contacts"]) -> Response:
        data = run(p, "report", f"export_{entity}", lambda ctx: {"data": excel_svc.export_entity(ctx, entity)})["data"]
        return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{entity}.xlsx"'})

    @app.post("/v1/excel/{entity}/preview")
    async def excel_preview(p: Who, entity: Literal["suppliers", "contacts"], file: UploadFile) -> dict:
        data = await file.read(max_bytes + 1)
        return run(p, "admin", "import_preview", excel_svc.import_preview, entity=entity, filename=file.filename or "upload.xlsx", data=data)

    @app.post("/v1/imports/{batch_id}/commit")
    def excel_commit(p: Who, batch_id: Id, body: ImportCommit) -> dict:
        return run(p, "admin", "import_commit", excel_svc.import_commit, batch_id=batch_id, resolutions=body.resolutions)

    @app.get("/v1/audit/export")
    def audit_export(p: Who) -> dict:
        """The tenant's audit trail and case history, with both hash chains re-verified."""
        return run(p, "audit", "audit_export", work.audit_export)

    # ---------------- health ----------------
    @app.get("/health")
    def health() -> JSONResponse:
        """Liveness + readiness: database reachable as the app role, OFAC list loaded, parsers registered."""
        out = {"status": "ok", "version": VERSION, "parsers": sorted(p.mime for p in parsers()),
               "retriever": s.retriever, "database": "ok"}
        try:
            with connect(s.app_dsn, s) as conn:
                row = conn.execute("select entries, as_of from sanctions_list where list = %s", (SDN_LIST,)).fetchone()
            out["sanctions_list"] = {"entries": row[0], "as_of": row[1]} if row else None
            if not row or not row[0]:
                out["status"] = "degraded"
        except psycopg.Error:
            out.update(status="unavailable", database="unreachable")
            return JSONResponse(out, status_code=503)
        return JSONResponse(out)

    # ---------------- documents ----------------
    @app.post("/v1/documents", status_code=201)
    async def upload(p: Who, file: UploadFile, response: Response, request: Request) -> dict:
        """Ingest one file (multipart field `file`). Re-sending the same file returns the existing document (200)."""
        demo_limit(p.tenant_id, request, "upload")
        data = await file.read(max_bytes + 1)  # never more than the limit + 1 byte in memory
        from starlette.concurrency import run_in_threadpool
        out = await run_in_threadpool(run, p, "write", "document_ingest", ingest_svc.ingest, tx=False,
                                      filename=file.filename or "", data=data, source="api")
        if out["status"] == "already_ingested":
            response.status_code = 200
        return out

    @app.get("/v1/documents")
    def list_documents(p: Who, since: datetime | None = None, limit: Annotated[int, Query(ge=1, le=100)] = 20,
                       offset: Annotated[int, Query(ge=0)] = 0) -> dict:
        return run(p, "read", "intake_list_new", q.list_documents, since=since, limit=limit, offset=offset)

    @app.get("/v1/documents/{document_id}")
    def get_document(p: Who, document_id: Id) -> dict:
        return run(p, "read", "document_get", q.get_document, document_id=document_id)

    @app.get("/v1/documents/{document_id}/classification")
    def classification(p: Who, document_id: Id) -> dict:
        return run(p, "read", "intake_classify_document", q.classify_document, document_id=document_id)

    @app.get("/v1/documents/{document_id}/file")
    def document_file(p: Who, document_id: Id) -> Response:
        out = run(p, "read", "document_file", lambda ctx, document_id: dict(zip(("filename", "mime", "data"),
                                                                                q.document_file(ctx, document_id))),
                  document_id=document_id)
        safe = "".join(c if c.isalnum() or c in "._-" else "_" for c in out["filename"])
        return Response(out["data"], media_type=out["mime"], headers={"Content-Disposition": f'inline; filename="{safe}"'})

    @app.get("/v1/documents/{document_id}/pages/{page}.png")
    def document_page(p: Who, document_id: Id, page: Annotated[int, Path(ge=1, le=500)]) -> Response:
        """One PDF page as a PNG (so the UI can draw field boxes over the real page)."""
        def render(ctx, document_id, page):
            import io

            import pypdfium2 as pdfium
            _, mime, data = q.document_file(ctx, document_id)
            if "pdf" not in mime:
                raise AppError("VALIDATION_ERROR", "Only PDF documents have rendered pages.")
            doc = pdfium.PdfDocument(data)
            if page > len(doc):
                raise AppError("NOT_FOUND", f"The document has {len(doc)} pages.")
            buf = io.BytesIO()
            doc[page - 1].render(scale=1.5).to_pil().save(buf, "PNG")
            return {"data": buf.getvalue()}
        out = run(p, "read", "document_page", render, document_id=document_id, page=page)
        return Response(out["data"], media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})

    @app.get("/v1/search")
    def search(p: Who, q_: Annotated[str, Query(alias="q", min_length=2, max_length=200)], doc_type: DocType | None = None,
               supplier_id: OptId = None, k: Annotated[int, Query(ge=1, le=20)] = 5) -> dict:
        """Keyword search over all ingested documents; every passage cites file name and page."""
        return run(p, "read", "documents_search", q.search, query=q_, doc_type=doc_type, supplier_id=supplier_id, k=k)

    # ---------------- invoices ----------------
    @app.get("/v1/invoices/{invoice_id}")
    def invoice(p: Who, invoice_id: Id) -> dict:
        return run(p, "read", "invoice_get", q.get_invoice, invoice_id=invoice_id)

    @app.get("/v1/invoices/{invoice_id}/fields")
    def invoice_fields(p: Who, invoice_id: Id) -> dict:
        return run(p, "read", "invoice_extract_fields", q.extract_fields, document_id=invoice_id)

    @app.get("/v1/invoices/{invoice_id}/evaluation")
    def evaluation(p: Who, invoice_id: Id) -> dict:
        return run(p, "read", "assurance_evaluate_invoice", q.evaluate_invoice, invoice_id=invoice_id)

    @app.get("/v1/invoices/{invoice_id}/duplicates")
    def duplicates(p: Who, invoice_id: Id) -> dict:
        return run(p, "read", "intake_detect_duplicate", q.detect_duplicate, document_id=invoice_id)

    # ---------------- contracts, ERP, vendors, reference ----------------
    @app.get("/v1/contracts/search")
    def contract_search(p: Who, q_: Annotated[str, Query(alias="q", min_length=2, max_length=200)], supplier_id: OptId = None,
                        k: Annotated[int, Query(ge=1, le=10)] = 5) -> dict:
        return run(p, "read", "contract_search_clauses", q.search_clauses, query=q_, supplier_id=supplier_id, k=k)

    @app.get("/v1/contracts/{supplier_id}")
    def contract(p: Who, supplier_id: Id, as_of: date | None = None) -> dict:
        return run(p, "read", "contract_get_terms", q.contract_terms, supplier_id=supplier_id, as_of=as_of)

    @app.get("/v1/purchase-orders/{po_number}")
    def purchase_order(p: Who, po_number: Annotated[int, Path(ge=1)]) -> dict:
        return run(p, "read", "erp_get_purchase_order", q.purchase_order, po_number=po_number)

    @app.get("/v1/suppliers/{supplier_id}")
    def supplier(p: Who, supplier_id: Id) -> dict:
        return run(p, "read", "vendor_get_profile", q.vendor_profile, supplier_id=supplier_id)

    @app.get("/v1/suppliers/{supplier_id}/history")
    def supplier_history(p: Who, supplier_id: Id, months: Annotated[int | None, Query(ge=1, le=24)] = None,
                         as_of: date | None = None) -> dict:
        return run(p, "read", "erp_supplier_history", q.supplier_history, supplier_id=supplier_id, months=months, as_of=as_of)

    @app.post("/v1/sanctions/screen")
    def screen(p: Who, body: ScreenRequest) -> dict:
        return run(p, "read", "vendor_screen_sanctions", q.screen_sanctions, name=body.name)

    @app.get("/v1/reference")
    def reference(p: Who) -> dict:
        """Reference data behind the checks, with availability and as_of dates."""
        return run(p, "read", "reference_status", q.reference_status)

    @app.get("/v1/policy")
    def policy(p: Who) -> dict:
        return run(p, "read", "ap_policy", q.ap_policy)

    return app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8000)
    args = ap.parse_args()
    s = Settings()
    setup_logging(s.log_level)
    uvicorn.run(create_app(Services.from_settings(s)), host=args.host, port=args.port, log_config=None)


if __name__ == "__main__":
    main()
