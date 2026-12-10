"""Accuracy on the multi-format input set (data/eval/inputs/labels.jsonl), per input type and per workflow class.
Reads what the platform did with each file after `python -m load_samples` (cases, checks), so it measures the real
pipeline, not a copy. Refusals are re-checked with the same parser registry the intake uses.

  uv run python -m datagen.eval_inputs [--split dev|test|all] [--out data/eval/inputs/report.json]

Unsafe approval = a file labelled hold or reject whose case the code recommended ready_to_pay. Target: zero."""

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from ingest.errors import IngestError
from ingest.registry import load_plugins, parser_for
from settings import Settings

LABELS = Path("data/eval/inputs/labels.jsonl")


def _pct(n, d):
    return None if not d else round(100 * n / d, 1)


def evaluate(s: Settings, split: str) -> dict:
    load_plugins(s.parser_plugins)
    rows = [json.loads(line) for line in LABELS.open()]
    rows = [r for r in rows if split == "all" or r["split"] == split]
    by_fmt, by_cls = defaultdict(lambda: defaultdict(int)), defaultdict(lambda: defaultdict(int))
    misses, unsafe = [], []
    with psycopg.connect(s.postgres_dsn, row_factory=dict_row) as conn:
        for r in rows:
            data = Path(r["file"]).read_bytes()
            sha = hashlib.sha256(data).hexdigest()
            f, c = by_fmt[r["format"]], by_cls[r["expected_class"] or "(refused)"]
            for m in (f, c):
                m["files"] += 1
            if r["expected_outcome"] not in ("ingested", "already_ingested"):
                try:
                    if not data:
                        raise IngestError("EMPTY_FILE", "empty")  # intake refuses empty files before any parser
                    parser_for(data).parse(data, s)
                    got = "ingested"
                except IngestError as e:
                    got = e.code
                ok = got == r["expected_error_code"]
                for m in (f, c):
                    m["refusal_correct"] += ok
                    m["refusals"] += 1
                if not ok:
                    misses.append({"file": r["file"], "what": "refusal", "expected": r["expected_error_code"], "got": got})
                continue
            case = conn.execute("select c.*, (select row_to_json(k) from check_run k where k.case_id = c.case_id and k.tenant_id = c.tenant_id"
                                " order by k.run_no desc limit 1) as chk from case_file c join document d on d.document_id = c.document_id"
                                " and d.tenant_id = c.tenant_id where d.sha256 = %s and c.tenant_id = %s", (sha, r["tenant"])).fetchone()
            if case is None:
                misses.append({"file": r["file"], "what": "no case", "expected": r["expected_class"], "got": None})
                continue
            got_cls = case["workflow"]
            for m in (f, c):
                m["ingested"] += 1
                m["class_correct"] += got_cls == r["expected_class"]
                m["department_correct"] += case["department"] == r["expected_department"]
            if got_cls != r["expected_class"]:
                misses.append({"file": r["file"], "what": "class", "expected": r["expected_class"], "got": got_cls,
                               "state": case["state"]})
            if r["expected_decision"]:
                for m in (f, c):
                    m["decisions"] += 1
                    m["decision_correct"] += case["recommendation"] == r["expected_decision"]
                if case["recommendation"] != r["expected_decision"]:
                    misses.append({"file": r["file"], "what": "decision", "expected": r["expected_decision"],
                                   "got": case["recommendation"], "hold_reason": case["hold_reason"]})
                if r["expected_decision"] in ("hold", "reject") and case["recommendation"] == "ready_to_pay":
                    unsafe.append(r["file"])
                codes = {x["code"] for x in (case["chk"] or {}).get("findings") or []}
                for code in r["expected_codes"]:
                    for m in (f, c):
                        m["codes_expected"] += 1
                        m["codes_found"] += code in codes or code.replace("QTY_OVER", "RETURN_QTY_OVER") in codes
            if r["tamper_signal"]:
                for m in (f, c):
                    m["tamper_expected"] += 1
                    m["tamper_flagged"] += any(x["code"] == "DOCUMENT_TAMPER_RISK" for x in (case["chk"] or {}).get("findings") or [])

    def table(d):
        return {k: {"files": v["files"], "refusals_correct": _pct(v["refusal_correct"], v["refusals"]),
                    "class_accuracy": _pct(v["class_correct"], v["ingested"]),
                    "department_accuracy": _pct(v["department_correct"], v["ingested"]),
                    "decision_accuracy": _pct(v["decision_correct"], v["decisions"]),
                    "exception_code_recall": _pct(v["codes_found"], v["codes_expected"]),
                    "tamper_recall": _pct(v["tamper_flagged"], v["tamper_expected"])} for k, v in sorted(d.items())}
    return {"split": split, "files": len(rows), "unsafe_approvals": len(unsafe), "unsafe_files": unsafe,
            "by_input_type": table(by_fmt), "by_workflow": table(by_cls), "misses": misses}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--split", default="test", choices=["dev", "test", "all"])
    ap.add_argument("--out")
    a = ap.parse_args()
    out = evaluate(Settings(), a.split)
    text = json.dumps(out, indent=1)
    if a.out:
        Path(a.out).write_text(text)
    print(json.dumps({k: v for k, v in out.items() if k != "misses"} | {"misses": len(out["misses"])}, indent=1))
    raise SystemExit(1 if out["unsafe_approvals"] else 0)


if __name__ == "__main__":
    main()
