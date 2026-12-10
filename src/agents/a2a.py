"""A2A server: our agents as standard Agent2Agent endpoints (official a2a-sdk), so other companies' agents and agent
platforms can call them.

  GET  /a2a/<agent>/.well-known/agent-card.json   Agent Card: skills (= tools), auth (bearer), endpoint
  POST /a2a/<agent>                               JSON-RPC (SendMessage), header A2A-Version: 1.0

Agents: `assistant` (the orchestrator: asks every relevant specialist and writes a cited answer) and each specialist
(audit, procurement, payments, knowledge: returns its facts). Callers authenticate with an API token (Authorization:
Bearer ...); the token's tenant, scopes and rate limit apply, and every call is audited, exactly as for the REST API
and MCP. Replies are one A2A Message with a text part (the answer) and a data part (citations, tool calls).
"""

import asyncio
import os

os.environ.setdefault("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")  # SDK's legacy tracing is deprecated; we trace in agent_run

from agents import orchestrator, tools
from agents.runtime import Run
from agents.specialists import SPECIALISTS
from services.auth import resolve
from services.runtime import AppError, Runtime, Services

ASSISTANT = ("assistant", "Assistant (orchestrator)", "Answers accounts-payable, procurement and audit questions from the "
             "caller's own records by asking the specialist agents; every fact is cited. Read-only.")


def _cards(svc: Services):
    from a2a.types import (AgentCapabilities, AgentCard, AgentInterface, AgentSkill, HTTPAuthSecurityScheme,
                           SecurityRequirement, SecurityScheme, StringList)

    base = svc.settings.public_base_url.rstrip("/")
    agents = [ASSISTANT] + [(s.name, s.title, s.description) for s in SPECIALISTS.values()]
    out = {}
    for name, title, desc in agents:
        tool_names = _tools(name)
        out[name] = AgentCard(
            name=title, description=desc, version="1.0.0",
            supported_interfaces=[AgentInterface(url=f"{base}/a2a/{name}", protocol_binding="JSONRPC", protocol_version="1.0")],
            capabilities=AgentCapabilities(streaming=False, push_notifications=False),
            default_input_modes=["text/plain"], default_output_modes=["text/plain", "application/json"],
            skills=[AgentSkill(id=t, name=t, description=tools.TOOLS[t].description, tags=[name]) for t in tool_names],
            security_schemes={"bearer": SecurityScheme(http_auth_security_scheme=HTTPAuthSecurityScheme(
                scheme="bearer", description="API token issued by this platform (tenant-scoped)"))},
            security_requirements=[SecurityRequirement(schemes={"bearer": StringList(list=[])})])
    return out


def _run_agent(ctx, name: str, question: str) -> dict:
    if name == "assistant":
        return orchestrator.answer(ctx, question)
    run = Run(ctx.conn, ctx.p.tenant_id, f"a2a:{name}")
    out = SPECIALISTS[name].handle(ctx, question, run)
    run.finish()
    facts = [s["text"] for s in out["sources"]]
    return {"answer": "\n".join(f"• {t}" for t in facts) or "No facts found.", "calls": out["calls"],
            "sources": out["sources"], "run_id": run.run_id}


def _executor(svc: Services, rt: Runtime, name: str):
    from a2a.helpers.proto_helpers import get_message_text, new_data_part, new_message, new_text_part
    from a2a.server.agent_execution import AgentExecutor

    class Executor(AgentExecutor):
        def _call(self, token: str, text: str) -> dict:
            p = resolve(svc.settings.app_dsn, token) if token else None
            try:
                return rt.call(p, "read", f"a2a_{name}", _run_agent, {"name": name, "question": text})
            except AppError as e:
                return {"answer": f"{e.code}: {e}", "error": e.envelope()}

        async def execute(self, context, event_queue):
            auth = (context.call_context.state.get("headers") or {}).get("authorization", "")
            token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            text = get_message_text(context.message) if context.message else ""
            out = await asyncio.to_thread(self._call, token, text)
            data = {k: out[k] for k in ("citations", "calls", "sources", "agents", "run_id", "mode", "error") if k in out}
            await event_queue.enqueue_event(new_message(
                [new_text_part(out["answer"]), new_data_part(_jsonable(data), media_type="application/json")],
                context_id=context.context_id))

        async def cancel(self, context, event_queue):
            raise NotImplementedError("answers are short; nothing to cancel")

    return Executor()


def _jsonable(x):
    import json
    return json.loads(json.dumps(x, default=str))


def _tools(name: str) -> list[str]:
    """The orchestrator offers every specialist's tools; a specialist its own."""
    return sorted({t for s in SPECIALISTS.values() for t in s.tools}) if name == ASSISTANT[0] else SPECIALISTS[name].tools


def mount(app, svc: Services, rt: Runtime) -> list[str]:
    """Add the A2A routes of every agent to the FastAPI app. Returns the agent names."""
    from a2a.server.request_handlers import DefaultRequestHandlerV2
    from a2a.server.routes import add_a2a_routes_to_fastapi, create_agent_card_routes, create_jsonrpc_routes
    from a2a.server.tasks import InMemoryTaskStore

    cards = _cards(svc)
    for name, card in cards.items():
        handler = DefaultRequestHandlerV2(agent_executor=_executor(svc, rt, name), task_store=InMemoryTaskStore(),
                                          agent_card=card)
        add_a2a_routes_to_fastapi(
            app, agent_card_routes=create_agent_card_routes(card, card_url=f"/a2a/{name}/.well-known/agent-card.json"),
            jsonrpc_routes=create_jsonrpc_routes(handler, rpc_url=f"/a2a/{name}"))
    return list(cards)


def card_summaries(svc: Services, tenant_id: str) -> list[dict]:
    """For the UI and docs: our agents (with their tools) and the tenant's external A2A agents."""
    base = svc.settings.public_base_url.rstrip("/")
    ours = [{"name": n, "title": t, "description": d, "kind": "orchestrator" if n == "assistant" else "specialist",
             "tools": _tools(n),
             "card_url": f"{base}/a2a/{n}/.well-known/agent-card.json"}
            for n, t, d in [ASSISTANT] + [(s.name, s.title, s.description) for s in SPECIALISTS.values()]]
    ext = [{"name": a["name"], "title": a["name"], "description": a.get("description", ""), "kind": "external",
            "tools": [], "card_url": a["url"].rstrip("/") + "/.well-known/agent-card.json"}
           for a in svc.a2a.get(tenant_id, [])]
    return ours + ext
