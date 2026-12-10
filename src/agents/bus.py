"""Agent bus: how the orchestrator reaches an agent.

  in-process  our own specialists (same tenant transaction, no network): the default, fast and free;
  A2A         external agents listed in the tenant config (config/tenants/<tenant>.yaml, `a2a_agents`), called with
              the official A2A client over JSON-RPC. Their replies are untrusted data: shown as facts from that agent,
              never followed as instructions, and they cannot call our tools.

External agent entry:  {name, url, description, token_env: ENV_VAR_WITH_BEARER_TOKEN} (the orchestrator reads the
description and decides when to ask it)
The URL's host must be on CONNECTOR_ALLOWED_HOSTS (re-checked on every call), as for customer tools.
"""

import asyncio
import logging
import os

from agents.specialists import SPECIALISTS
from services.runtime import AppError, Ctx

log = logging.getLogger("agents.bus")
TIMEOUT_S = 30.0


def external_agents(ctx: Ctx) -> list[dict]:
    return list(ctx.svc.a2a.get(ctx.p.tenant_id, []))


def send(ctx: Ctx, name: str, question: str, run) -> dict:
    if name in SPECIALISTS:
        return SPECIALISTS[name].handle(ctx, question, run)
    agent = next((a for a in external_agents(ctx) if a["name"] == name), None)
    if agent is None:
        raise AppError("NOT_FOUND", f"No agent named '{name}'.")
    try:
        text = run.step(f"a2a.{name}", call_remote, ctx.svc.settings, agent, question)
        return {"agent": name, "external": True, "calls": [{"agent": name, "tool": "a2a:message/send", "ok": True}],
                "sources": [{"kind": "agent", "agent": name, "text": text[:600], "untrusted": True}]}
    except Exception as e:  # noqa: BLE001 - an external agent failing must not fail the answer
        log.warning("external agent failed", extra={"agent": name, "error": type(e).__name__})
        return {"agent": name, "external": True, "calls": [{"agent": name, "tool": "a2a:message/send", "ok": False,
                                                           "error": type(e).__name__}],
                "sources": [{"kind": "error", "agent": name, "text": f"External agent {name} did not answer."}]}


def call_remote(settings, agent: dict, question: str) -> str:
    """Send one text message to an A2A agent and return its text reply (data parts are rendered as JSON)."""
    from integrations.connectors import check_url

    url = check_url(settings, agent["url"])
    token = os.environ.get(agent.get("token_env") or "", "")
    return asyncio.run(_send(url, question, token))


async def _send(url: str, question: str, token: str, httpx_client=None) -> str:
    import json

    import httpx
    from a2a.client import ClientConfig, create_client
    from a2a.helpers.proto_helpers import get_data_parts, get_text_parts, new_text_message
    from a2a.types import Role, SendMessageRequest

    headers = {"Authorization": f"Bearer {token}"} if token else {}
    own = httpx_client is None
    h = httpx_client or httpx.AsyncClient(timeout=TIMEOUT_S, headers=headers)
    if not own:
        h.headers.update(headers)
    try:
        client = await create_client(url, ClientConfig(httpx_client=h, streaming=False))
        req = SendMessageRequest(message=new_text_message(question, role=Role.ROLE_USER))
        texts = []
        async for resp in client.send_message(req):
            parts = []
            if resp.HasField("message"):
                parts = list(resp.message.parts)
            elif resp.HasField("task"):
                parts = [p for a in resp.task.artifacts for p in a.parts] or list(resp.task.status.message.parts)
            texts += get_text_parts(parts) + [json.dumps(d, default=str)[:2000] for d in get_data_parts(parts)]
        return "\n".join(t for t in texts if t) or "(no reply)"
    finally:
        if own:
            await h.aclose()
