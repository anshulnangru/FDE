"""End-to-end dataset checks. Needs data/generated/wwi_snapshot.json and data/source/ofac/sdn.csv
(produced by `uv run python -m generate_scenarios`); skipped when they are absent (e.g. in CI)."""

import json
from pathlib import Path

import pytest

SNAP = Path("data/generated/wwi_snapshot.json")
pytestmark = pytest.mark.skipif(not (SNAP.exists() and Path("data/source/ofac/sdn.csv").exists()),
                                reason="dataset sources not downloaded")


@pytest.fixture(scope="module")
def two_runs(tmp_path_factory):
    from generate_scenarios import generate

    snap = json.loads(SNAP.read_text())
    runs = []
    for name in ("a", "b"):
        root = tmp_path_factory.mktemp(name)
        runs.append((root, generate(snap, root / "gen", root / "eval", seed=7, scale=0.25)))
    return runs


def test_same_seed_gives_identical_bytes(two_runs):
    (_, a), (_, b) = two_runs
    assert a["files"] == b["files"]


def test_small_scale_run_is_valid(two_runs):
    from validate_dataset import validate

    import validate_dataset

    root, _ = two_runs[0]
    validate_dataset.MIN_PER_EXCEPTION = 2  # scale 0.25 has 3 per type
    try:
        assert validate(root / "gen", root / "eval")["status"] == "valid"
    finally:
        validate_dataset.MIN_PER_EXCEPTION = 10
