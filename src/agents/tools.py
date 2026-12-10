"""The agents' tool layer: one registry, used by the in-app specialists, the A2A endpoints and the MCP server.

Every tool is read-only and runs inside the caller's tenant transaction (RLS) with the caller's principal. A tool
returns *sources*: small facts with a text the model may quote and a reference the UI can open. Live business data
(POs, suppliers, payments, cases) is read from the database at call time, so answers are as fresh as the records.
Nothing here changes data; agents can only *propose* actions (see orchestrator), which a person then takes in the UI.
"""

import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from rapidfuzz import fuzz, process

from core.engine import ReferenceUnavailable
from services import queries as q
from services import work
from services.runtime import AppError, Ctx

POLICY_DIR = Path("data/policy")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    params: dict = field(default_factory=dict)   # name -> (json type, description, required)
    fn: object = None

    def spec(self) -> dict:
        """JSON-schema style description (for model planning, Agent Cards and docs)."""
        return {"name": self.name, "description": self.description, "parameters": {
            "type": "object", "required": [n for n, (_, _, req) in self.params.items() if req],
            "properties": {n: {"type": t, "description": d} for n, (t, d, _) in self.params.items()}}}


def _when(v) -> str:
    """Timestamps as people read them: 2026-12-03 17:45 UTC (dates stay dates)."""
    t = str(v or "n/a")
    return f"{t[:10]} {t[11:16]} UTC" if len(t) > 16 and t[10] in "T " else t


def _src(kind: str, text: str, **ref) -> dict:
    return {"kind": kind, "text": text[:600], **{k: v for k, v in ref.items() if v is not None}}


# ---------------------------------------------------------------- live data (SQL / ERP at call time)
def case_status(ctx: Ctx, case_id: str) -> list[dict]:
    c = work.get_case(ctx, case_id.upper())
    case = c["case"]
    out = [_src("case", f"Case {case['case_id']} '{case['title']}': {case['workflow']} in state {case['state']} "
                f"({c['workflow']['state_meaning']}); recommendation {case['recommendation']}; owner {case.get('owner') or 'none'}; "
                f"department {case['department']}; priority {case['priority']}; due {_when(case.get('due_at'))}.",
                case_id=case["case_id"], state=case["state"], workflow=case["workflow"])]
    for f in (c["checks"] or {}).get("findings", [])[:8]:
        s = (f.get("sources") or [{}])[0]
        out.append(_src("finding", f"{f['code']}{' (waived)' if f.get('waived') else ''}: {f['message']}",
                        case_id=case["case_id"], filename=s.get("filename"), page=s.get("page")))
    for e in c["timeline"][-5:]:
        out.append(_src("history", f"{_when(e['ts'])}: {e['actor']} {e['action']} {e.get('from_state') or ''} -> "
                        f"{e.get('to_state') or ''} {e.get('reason') or ''}".strip(), case_id=case["case_id"]))
    return out


def case_search(ctx: Ctx, text: str | None = None, state: str | None = None, open_only: bool = True) -> list[dict]:
    rows = work.list_cases(ctx, q=text or None, state=state or None, open_only=open_only, limit=10)["items"]
    return [_src("case", f"Case {r['case_id']} '{r['title']}': {r['workflow']}, state {r['state']}, recommendation "
                 f"{r['recommendation']}, priority {r['priority']}, due {_when(r.get('due_at'))}.",
                 case_id=r["case_id"], state=r["state"], workflow=r["workflow"]) for r in rows]


def po_status(ctx: Ctx, po_number: int) -> list[dict]:
    po = q.purchase_order(ctx, int(po_number))
    p, lines = po["purchase_order"], po["purchase_order"].get("lines", [])
    open_lines = sum(1 for ln in lines if (ln.get("received_qty") or 0) < (ln.get("ordered_qty") or 0))
    head = (f"PO {po_number}: ERP supplier {p.get('supplier_id')}, ordered {p.get('order_date')}, expected "
            f"{p.get('expected_delivery_date') or 'n/a'}, supplier reference {p.get('supplier_reference') or 'n/a'}; "
            f"{len(lines)} line(s), {open_lines} not fully received; ERP data as of {po['erp_as_of']}.")
    out = [_src("purchase_order", head, po_number=int(po_number))]
    for ln in lines[:10]:
        out.append(_src("po_line", f"PO {po_number} line {ln.get('line_id')}: {ln.get('description')}: ordered "
                        f"{ln.get('ordered_qty')}, received {ln.get('received_qty')}, unit price {ln.get('unit_price')}.",
                        po_number=int(po_number)))
    return out


def _supplier_id(ctx: Ctx, supplier: str) -> tuple[str, str]:
    rows = ctx.conn.execute("select supplier_id, name from supplier").fetchall()
    exact = next((r for r in rows if r["supplier_id"].lower() == supplier.strip().lower()), None)
    if exact:
        return exact["supplier_id"], exact["name"]
    best = process.extractOne(supplier, {r["supplier_id"]: r["name"] for r in rows}, scorer=fuzz.WRatio, score_cutoff=80)
    if best is None:
        raise AppError("NOT_FOUND", f"No supplier matches '{supplier}'.")
    return best[2], best[0]


def supplier_info(ctx: Ctx, supplier: str) -> list[dict]:
    sid, name = _supplier_id(ctx, supplier)
    p = q.vendor_profile(ctx, sid)
    out = [_src("supplier", f"Supplier {name} ({sid}): {p['status']}, payment terms {p['payment_days']} days, PO required "
                f"{p['po_required']}, category {p['category']}, bank account {p['bank_account_masked']}, risk flags "
                f"{', '.join(p['risk_flags']) or 'none'}.", supplier_id=sid)]
    try:
        h = q.supplier_history(ctx, sid, months=12)
        out.append(_src("supplier_history", f"{name}: {h['invoices_count']} invoices in the last 12 months, total "
                        f"{h['total']}, open balance {h['open_balance']} (ERP as of {h.get('erp_as_of')}).", supplier_id=sid))
    except (AppError, ReferenceUnavailable):
        pass
    return out


def sanctions_check(ctx: Ctx, name: str) -> list[dict]:
    r = q.screen_sanctions(ctx, name)
    m = "; ".join(f"{x['sdn_name']} ({x['score']})" for x in r["matches"][:3]) or "no close names"
    return [_src("sanctions", f"Sanctions screening of '{name}' against {r['list']} (list as of {r['list_as_of']}): "
                 f"{r['result']}. Closest: {m}. A match is a signal for a person to review, not a final decision.")]


def payments_due(ctx: Ctx, days: int = 7) -> list[dict]:
    days = max(0, min(int(days), 365))
    until = date.today() + timedelta(days=days)
    rows = ctx.conn.execute("select case_id, supplier_name, invoice_number, amount, currency, due_date from payment "
                            "where status = 'queued' and (due_date is null or due_date <= %s) "
                            "order by due_date nulls last limit 20", (until,)).fetchall()
    total = sum(r["amount"] for r in rows) if rows else 0
    out = [_src("payments", f"{len(rows)} queued payment(s) due by {until.isoformat()} (or with no due date), total "
                f"{total:.2f}. Payments are released by a person in the payment system; this system never moves money.")]
    out += [_src("payment", f"{r['supplier_name']} invoice {r['invoice_number']}: {r['amount']:.2f} {r['currency']}, due "
                 f"{r['due_date'] or 'not set'}.", case_id=r["case_id"]) for r in rows]
    return out


def contract_terms(ctx: Ctx, supplier: str) -> list[dict]:
    sid, name = _supplier_id(ctx, supplier)
    t = q.contract_terms(ctx, sid)
    doc = t.get("document") or {}
    out = [_src("contract", f"Contract {t['contract_id']} with {name}: {t['status']} (effective {t['effective']} to "
                f"{t['expiry']}), payment terms {t['payment_terms_days']} days, currency {t['currency']}, tax rate "
                f"{t['tax_rate']}.", supplier_id=sid, document_id=doc.get("document_id"), filename=doc.get("filename"))]
    for c in (t.get("clauses") or [])[:5]:
        out.append(_src("clause", str(c), supplier_id=sid, document_id=doc.get("document_id"), filename=doc.get("filename")))
    return out


# ---------------------------------------------------------------- knowledge (search)
def search_documents(ctx: Ctx, query: str, doc_type: str | None = None) -> list[dict]:
    terms = " OR ".join(re.findall(r"[A-Za-z0-9-]{3,}", query)[:12]) or query  # the agent writes the key words
    hits = ctx.svc.retriever.search(ctx.conn, terms, 5, doc_type=doc_type or None)
    return [_src("document", re.sub(r"</?b>", "", h.snippet), document_id=h.document_id, filename=h.filename, page=h.page) for h in hits]


def policy_lookup(ctx: Ctx, query: str) -> list[dict]:
    """Company policies are files under data/policy, read at call time (always the current version)."""
    words = {w.lower()[:5] for w in re.findall(r"[A-Za-z]{4,}", query)}  # crude stem: approve ~ approval
    scored = []
    for f in sorted(POLICY_DIR.glob("*.md")):
        for sec in re.split(r"\n(?=## )", f.read_text()):
            title = sec.splitlines()[0].lstrip("# ").strip()
            score = sum(sec.lower().count(w) for w in words - {"what", "does", "polic", "about", "which", "where"})
            if score:
                scored.append((score, f.name, title, sec))
    scored.sort(key=lambda x: -x[0])
    return [_src("policy", sec.strip(), filename=fn, section=title) for _, fn, title, sec in scored[:3]]


# ---------------------------------------------------------------- any table the config exposes (read-only SQL)
def _exposed() -> dict:
    import ai
    return ai.config()["data"]["tables"]


def data_catalog(ctx: Ctx, table: str | None = None) -> list[dict]:
    """The tables and columns agents may query, read from the database itself (so new columns appear on their own)."""
    exposed = _exposed()
    names = [table] if table else list(exposed)
    if table and table not in exposed:
        raise AppError("VALIDATION_ERROR", f"Table '{table}' is not available. Available: {', '.join(exposed)}.")
    rows = ctx.conn.execute("select table_name, column_name, data_type from information_schema.columns where "
                            "table_schema = 'public' and table_name = any(%s) order by table_name, ordinal_position",
                            (names,)).fetchall()
    out = []
    for t in names:
        cols = [f"{r['column_name']} ({r['data_type']})" for r in rows if r["table_name"] == t
                and (exposed[t] == "*" or r["column_name"] in exposed[t]) and r["column_name"] != "tenant_id"]
        out.append(_src("catalog", f"Table {t}: {', '.join(cols)}", table=t))
    return out


def query_data(ctx: Ctx, sql: str) -> list[dict]:
    """One read-only SELECT over the exposed tables, as the caller's company, in a separate read-only transaction."""
    from agents import sqlguard

    cfg = __import__("ai").config()["data"]
    exposed = _exposed()
    cols: dict[str, set] = {}
    for r in ctx.conn.execute("select table_name, column_name from information_schema.columns where table_schema = "
                              "'public' and table_name = any(%s)", (list(exposed),)).fetchall():
        cols.setdefault(r["table_name"], set()).add(r["column_name"])
    safe = sqlguard.check(sql, exposed, cols)
    from services.db import connect
    from psycopg.rows import dict_row

    s = ctx.svc.settings
    with connect(s.app_dsn, s, row_factory=dict_row) as conn:
        conn.read_only = True
        with conn.transaction():
            conn.execute("select set_config('app.tenant', %s, true)", (ctx.p.tenant_id,))
            conn.execute(f"set local statement_timeout = {int(cfg['timeout_ms'])}")
            try:
                rows = conn.execute(f"select * from ({safe}) as q limit {int(cfg['max_rows']) + 1}").fetchall()
            except Exception as e:  # noqa: BLE001 - a bad query is the agent's to fix: tell it what Postgres said
                raise AppError("VALIDATION_ERROR", f"The query failed: {str(e).splitlines()[0][:300]}") from None
    more = len(rows) > cfg["max_rows"]
    rows = rows[:cfg["max_rows"]]
    import json
    out = [_src("query", f"Query returned {len(rows)}{'+' if more else ''} row(s): {sql[:300]}")]
    out += [_src("row", json.dumps(r, default=str)[:500], case_id=r.get("case_id") if isinstance(r.get("case_id"), str) else None)
            for r in rows[:20]]
    return out


S, I, B = "string", "integer", "boolean"
TOOLS: dict[str, Tool] = {t.name: t for t in [
    Tool("case_status", "Current state, recommendation, findings and recent history of one case.",
         {"case_id": (S, "Case id, like C-0123456789", True)}, case_status),
    Tool("case_search", "Find cases by text (id, title, supplier) and/or state.",
         {"text": (S, "Search text", False), "state": (S, "Workflow state", False), "open_only": (B, "Only open cases", False)},
         case_search),
    Tool("po_status", "A purchase order from the ERP: supplier, dates, lines ordered vs received.",
         {"po_number": (I, "PO number", True)}, po_status),
    Tool("supplier_info", "Supplier master record (status, terms, masked bank, risk flags) and 12-month invoice history.",
         {"supplier": (S, "Supplier name or id", True)}, supplier_info),
    Tool("sanctions_check", "Screen a name against the OFAC SDN list.", {"name": (S, "Company name", True)}, sanctions_check),
    Tool("payments_due", "Audited payments waiting for release, due within N days.",
         {"days": (I, "Days ahead (default 7)", False)}, payments_due),
    Tool("contract_terms", "Current contract terms and clauses for a supplier.",
         {"supplier": (S, "Supplier name or id", True)}, contract_terms),
    Tool("search_documents", "Search ingested documents (hybrid keyword + vector when configured). Cites file and page.",
         {"query": (S, "What to look for", True), "doc_type": (S, "invoice|contract|credit_note|quote|statement|other", False)},
         search_documents),
    Tool("policy_lookup", "Find the company policy sections that answer a question.", {"query": (S, "Question", True)},
         policy_lookup),
    Tool("data_catalog", "List the tables and columns you may query (call first; optionally one table).",
         {"table": (S, "One table name", False)}, data_catalog),
    Tool("query_data", "Run one read-only PostgreSQL SELECT over the catalog tables (your company's rows only). Use "
         "aggregates and WHERE clauses; JSON columns use ->> . Max 50 rows.", {"sql": (S, "One SELECT statement", True)},
         query_data),
]}


def call(ctx: Ctx, name: str, args: dict) -> list[dict]:
    """Run one tool with validated arguments (unknown tool or argument, missing required argument -> VALIDATION_ERROR)."""
    t = TOOLS.get(name)
    if t is None:
        raise AppError("VALIDATION_ERROR", f"Unknown tool '{name}'.")
    extra = set(args) - set(t.params)
    missing = [n for n, (_, _, req) in t.params.items() if req and args.get(n) in (None, "")]
    if extra or missing:
        raise AppError("VALIDATION_ERROR", f"Tool {name}: unknown {sorted(extra)} / missing {missing}.")
    return t.fn(ctx, **args)
