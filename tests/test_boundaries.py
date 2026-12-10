"""Product code never reads evaluation labels: data/eval is for scoring only. The product packages are scanned
for any reference to it (the dataset generator and validator are dev tools and may write/read it)."""

from pathlib import Path

PRODUCT = ["agents", "workflow", "integrations", "worker.py", "jobs.py", "ai.py", "storage.py", "api", "core", "extraction", "ingest", "mcp_server", "parsers", "reference", "retrieval", "services",
           "load_reference.py", "load_samples.py", "settings.py", "logs.py"]


def test_product_code_never_reads_eval_data():
    offenders = []
    for item in PRODUCT:
        p = Path("src") / item
        for f in ([p] if p.is_file() else p.rglob("*.py")):
            text = f.read_text()
            if "data/eval" in text or "ground_truth" in text or "golden_qa" in text:
                offenders.append(str(f))
    assert not offenders, offenders


def test_every_module_is_classified_as_product_or_datagen():
    known = {Path("src") / p for p in PRODUCT} | {Path("src/datagen"), Path("src/__init__.py")}
    loose = [str(p) for p in Path("src").iterdir() if p.name != "__pycache__" and p not in known]
    assert not loose, f"classify these as product (PRODUCT list) or move them into datagen: {loose}"


def test_product_code_never_imports_the_data_generator():
    import ast
    offenders = []
    for item in PRODUCT:
        p = Path("src") / item
        for f in ([p] if p.is_file() else p.rglob("*.py")):
            for node in ast.walk(ast.parse(f.read_text())):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                    [node.module or ""] if isinstance(node, ast.ImportFrom) else []
                if any(n == "datagen" or n.startswith("datagen.") for n in names):
                    offenders.append(str(f))
    assert not offenders, offenders
