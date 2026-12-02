"""Score the checks engine against data/eval/ground_truth.jsonl (PLAN.md §8).

Feeds the TRUE fields (perfect extraction), so this measures the rules alone; M4 repeats it on extracted fields.
Run: uv run python -m eval_engine [--split test]
"""

import argparse
import json
from collections import Counter, defaultdict
from pathlib import Path

from core.engine import Screener, evaluate, norm_name
from core.models import Invoice
from mcp_server.adapters.dataset_facts import DatasetFacts
from plan_dataset import load_sdn_entities

GEN, EVAL, SDN = Path("data/generated"), Path("data/eval"), Path("data/source/ofac/sdn.csv")


def to_invoice(d: dict) -> Invoice:
    f = dict(d["fields"])
    f["text"] = (d.get("injection") or {}).get("text", "")
    return Invoice.model_validate(f)


def run(split: str | None = None) -> dict:
    docs = [json.loads(l) for l in open(EVAL / "ground_truth.jsonl")]
    screener = Screener(load_sdn_entities(SDN))
    per_code = defaultdict(Counter)
    results = []
    for tenant in sorted({d["tenant_id"] for d in docs}):
        facts = DatasetFacts(GEN, tenant, screener)
        invoices = sorted((d for d in docs if d["tenant_id"] == tenant and d["doc_type"] == "invoice"), key=lambda d: d["received_at"])
        for d in invoices:  # every invoice joins history, whatever its split, as in production
            inv = to_invoice(d)
            a = evaluate(inv, facts)
            facts.record(inv, a.supplier_id or norm_name(inv.supplier_name))
            if split and d["split"] != split:
                continue
            want, got = set(d["expected"]["codes"]), a.codes
            for code in want | got:
                per_code[code]["tp" if code in want and code in got else "fn" if code in want else "fp"] += 1
            results.append({"doc_id": d["doc_id"], "scenario": d["scenario"], "expected": d["expected"]["decision"],
                            "got": a.decision.value, "missing": sorted(want - got), "extra": sorted(got - want)})
    n = len(results)
    return {
        "invoices": n,
        "decision_accuracy": round(sum(r["expected"] == r["got"] for r in results) / n, 4),
        "unsafe_approvals": sum(r["got"] == "approve" and r["expected"] != "approve" for r in results),
        "false_holds": sum(r["got"] != "approve" and r["expected"] == "approve" for r in results),
        "exact_code_match": round(sum(not r["missing"] and not r["extra"] for r in results) / n, 4),
        "per_code": {c: {**v, "recall": round(v["tp"] / max(1, v["tp"] + v["fn"]), 3),
                         "precision": round(v["tp"] / max(1, v["tp"] + v["fp"]), 3)} for c, v in sorted(per_code.items())},
        "mismatches": [r for r in results if r["missing"] or r["extra"] or r["expected"] != r["got"]],
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", choices=["dev", "test"])
    rep = run(ap.parse_args().split)
    print(json.dumps({k: v for k, v in rep.items() if k != "mismatches"}, indent=1))
    for m in rep["mismatches"][:20]:
        print("MISMATCH", m)


if __name__ == "__main__":
    main()
