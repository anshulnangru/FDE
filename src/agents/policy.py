"""Which agent may call which tool: declared in config/ai.yaml (agents.<name>.tools), checked in code before every
tool call, default deny.

The list sits outside the agents' prompts, so no instruction in a question, document or model reply can widen it
(prompt injection cannot add a tool). Every tool is read-only; agents never change data (they recommend, a person acts).
"""

import ai
from services.runtime import AppError


def agent_tools(agent: str) -> frozenset[str]:
    return frozenset((ai.config()["agents"].get(agent) or {}).get("tools") or ())


def authorize(agent: str, tool: str, principal) -> None:
    if tool not in agent_tools(agent):
        raise AppError("FORBIDDEN", f"Agent '{agent}' may not call tool '{tool}'.")
    if "read" not in principal.scopes:
        raise AppError("FORBIDDEN", "The caller may not read data.")
