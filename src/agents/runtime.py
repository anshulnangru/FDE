"""Agent runs: every step is recorded in agent_run (name, timing, ok/error, output summary, tokens, cost), with a
step limit, a cost limit and per-step timeouts."""

import json
import os
import time
import uuid

from psycopg.types.json import Jsonb

from agents.llm import LlmUnavailable, make_provider

MAX_STEPS = int(os.environ.get("AGENT_MAX_STEPS", "40"))  # plan + workers (tools, model calls) + compose
MAX_COST_USD = float(os.environ.get("AGENT_MAX_COST_USD", "0.50"))
STEP_TIMEOUT_S = float(os.environ.get("AGENT_STEP_TIMEOUT_S", "60"))


class BudgetExceeded(Exception):
    pass


class Run:
    def __init__(self, conn, tenant: str, agent: str, case_id: str | None = None):
        self.conn, self.tenant, self.agent, self.case_id = conn, tenant, agent, case_id
        self.llm = make_provider("big")  # the decision-maker; worker agents use make_provider("small") via ask(tier=)
        self._tiers = {"big": self.llm}
        self.run_id, self.steps, self.cost, self.tokens = f"run-{uuid.uuid4().hex[:12]}", [], 0.0, [0, 0]
        conn.execute("insert into agent_run (tenant_id, run_id, case_id, agent, status, provider) values (%s,%s,%s,%s,'running',%s)",
                     (tenant, self.run_id, case_id, agent, self.llm.name))

        self.models: list[str] = []  # which model answered each call (fallbacks are visible in the trace)

    def step(self, name: str, fn, *args, **kw):
        if len(self.steps) >= MAX_STEPS:
            raise BudgetExceeded(f"step limit {MAX_STEPS} reached")
        t0 = time.perf_counter()
        rec = {"name": name, "ok": False}
        try:
            out = fn(*args, **kw)
            rec.update(ok=True, output=out)
            return out
        except Exception as e:
            rec["error"] = f"{type(e).__name__}: {e}"[:300]
            raise
        finally:
            rec["ms"] = int((time.perf_counter() - t0) * 1000)
            self.steps.append(json.loads(json.dumps(rec, default=str)))
            self._save("running")

    def ask(self, name: str, system: str, user: str, max_tokens: int = 1200, tier: str = "big") -> str | None:
        """One model call as a step. None when no model is available (caller uses deterministic output)."""
        if self.cost >= MAX_COST_USD:
            raise BudgetExceeded(f"cost limit ${MAX_COST_USD} reached")
        llm = self._tiers.get(tier) or self._tiers.setdefault(tier, make_provider(tier))

        def call():
            r = llm.complete(system, user, max_tokens=max_tokens, timeout=STEP_TIMEOUT_S)
            self.cost += r.cost_usd
            self.tokens[0] += r.tokens_in
            self.tokens[1] += r.tokens_out
            self.models.append(f"{name}: {r.provider}/{r.model}")
            return r.text
        try:
            return self.step(name, call)
        except LlmUnavailable:
            return None

    def finish(self, status: str = "done", error: str | None = None):
        self._save(status, error, final=True)

    def _save(self, status, error=None, final=False):
        self.conn.execute("update agent_run set status = %s, steps = %s, tokens_in = %s, tokens_out = %s, cost_usd = %s, error = %s,"
                          " finished_at = case when %s then now() else finished_at end where run_id = %s",
                          (status, Jsonb(self.steps), self.tokens[0], self.tokens[1], round(self.cost, 4), error, final, self.run_id))
