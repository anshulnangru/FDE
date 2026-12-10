"""Sample-PDF generator checks: reproducible bytes and a valid PDF-only dataset, from the committed reference data."""

import json
from pathlib import Path

import pytest

SNAP = Path("data/reference/wwi_erp_snapshot.json")


@pytest.fixture(scope="module")
def two_runs(tmp_path_factory):
    from datagen.generate_scenarios import generate

    snap = json.loads(SNAP.read_text())
    runs = []
    for name in ("a", "b"):
        root = tmp_path_factory.mktemp(name)
        runs.append((root, generate(snap, root / "gen", root / "eval", seed=7, scale=0.25)))
    return runs


def test_same_seed_gives_identical_bytes(two_runs):
    (_, a), (_, b) = two_runs
    assert a["files"] == b["files"]


def test_small_scale_run_is_valid(two_runs, monkeypatch):
    from datagen.validate_dataset import validate

    from datagen import validate_dataset

    root, _ = two_runs[0]
    monkeypatch.setattr(validate_dataset, "MIN_PER_EXCEPTION", 2)  # scale 0.25 has 3 per type
    assert validate(root / "gen", root / "eval")["status"] == "valid"


def test_reference_files_match_their_manifest():
    import hashlib

    import yaml

    for e in yaml.safe_load(Path("data/reference/manifest.yaml").read_text()):
        assert hashlib.sha256(Path(e["path"]).read_bytes()).hexdigest() == e["sha256"], e["id"]
        assert e["as_of"]
