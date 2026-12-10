"""datagen.inputs: deterministic, covers every class x several formats and every bad-file type, labels match files.

Heavy renderers (scan/OCR-like raster, espeak) are stubbed for the two full planner runs; their own determinism is
checked once on small inputs."""

import hashlib
import json
from collections import defaultdict
from decimal import Decimal
from pathlib import Path

import pytest

from datagen import inputs

CLASSES = {"payment_request", "return", "purchase_order", "stuck_stock", "error", "hazard", "other"}
BAD = {"corrupt_pdf_truncated": "CORRUPT", "encrypted_pdf": "ENCRYPTED", "empty_file": "EMPTY_FILE", "oversized_file": "TOO_LARGE",
       "unsupported_docx": "UNSUPPORTED_FORMAT", "unsupported_binary": "UNSUPPORTED_FORMAT", "zip_bomb_xlsx": "UNSAFE_ARCHIVE",
       "decompression_bomb_png": "UNSAFE_ARCHIVE", "corrupt_audio": "CORRUPT", "silent_audio": "NO_TEXT", "nul_bytes_text": "CORRUPT"}


def _run(root: Path, seed: int) -> tuple[list[dict], dict]:
    labels = inputs.generate(root / "gen", root / "labels.jsonl", seed=seed)
    hashes = {l["file"].split("/gen/", 1)[1]: hashlib.sha256(Path(l["file"]).read_bytes()).hexdigest()
              for l in labels if "oversized" not in l["scenario"]}
    return labels, hashes


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(inputs, "_visual", lambda pdf, fmt, seed: pdf + fmt.encode() + seed.encode())
        mp.setattr(inputs, "speech", lambda text, fmt, seed: f"{fmt}:{seed}:{text}".encode())
        mp.setattr(inputs.rd, "scan", lambda pdf, seed, as_pdf: pdf)
        return {name: (_run(tmp_path_factory.mktemp(name), seed)) for name, seed in [("a", 11), ("b", 11), ("c", 12)]}


def test_same_seed_same_labels_and_bytes(runs):
    (la, ha), (lb, hb), (_, hc) = runs["a"], runs["b"], runs["c"]
    strip = lambda ls: [{k: v for k, v in l.items() if k != "file"} for l in ls]  # noqa: E731
    assert strip(la) == strip(lb) and ha == hb
    assert ha != hc


def test_every_class_in_several_formats(runs):
    labels, _ = runs["a"]
    for tenant in ("wwi", "nwt"):
        fmts = defaultdict(set)
        for l in labels:
            if l["tenant"] == tenant and l["expected_outcome"] == "ingested":
                fmts[l["expected_class"]].add(l["format"])
        assert set(fmts) == CLASSES
        assert all(len(f) >= 4 for f in fmts.values()), dict(fmts)
        assert {"pdf_native", "pdf_scanned", "image_png", "image_jpg", "csv", "xlsx", "txt"} <= fmts["payment_request"]
        assert {"audio_wav", "audio_mp3", "audio_ogg"} <= set().union(*fmts.values())
    assert 120 <= sum(l["tenant"] == "wwi" for l in labels) <= 200


def test_every_bad_file_type_present(runs):
    labels, _ = runs["a"]
    for tenant in ("wwi", "nwt"):
        refused = {l["scenario"]: l["expected_error_code"] for l in labels if l["tenant"] == tenant and l["expected_outcome"] == "refused"}
        assert refused == BAD
    big = next(l for l in labels if l["scenario"] == "oversized_file")
    assert Path(big["file"]).stat().st_size > 20 * 2**20


def test_labels_reference_files_and_manifest(runs):
    labels, _ = runs["a"]
    for tenant in ("wwi", "nwt"):
        mine = [l for l in labels if l["tenant"] == tenant]
        manifest = json.loads((Path(mine[0]["file"]).parents[1] / "inputs.json").read_text())
        assert [m["file"] for m in manifest] == [l["file"] for l in mine]
        assert all(set(m) == {"file", "filename", "received_at"} and Path(m["file"]).is_file() for m in manifest)
        assert min(m["received_at"] for m in manifest) > "2016-05-24T23:59"  # after the existing samples


def test_invoice_labels_follow_the_policy(runs):
    labels, _ = runs["a"]
    by = defaultdict(list)
    for l in labels:
        by[l["scenario"]].append(l)
    assert all(l["expected_decision"] == "ready_to_pay" and not l["expected_codes"] for l in by["clean_invoice"])
    assert all(l["expected_codes"] == ["QTY_OVER_RECEIVED"] for l in by["partial_delivery_billed_over_received"])
    assert all(l["expected_decision"] == "reject" for l in by["duplicate_exact_other_format"] + by["sanctions_hit"])
    assert all(l["expected_outcome"] == "already_ingested" for l in by["same_file_twice"])
    assert all(l["tamper_signal"] for l in by["tampered_pdf_metadata"])
    assert all(l["expected_priority"] == "critical" for l in by["hazard_message"])
    assert sum(l["ambiguous"] for l in labels) >= 6
    # re-sends arrive after their originals
    first = {t: min(l["received_at"] for l in by["duplicate_exact_other_format"] if l["tenant"] == t) for t in ("wwi", "nwt")}
    assert all(l["received_at"] < first[l["tenant"]] for l in by["clean_invoice"])


def test_split_is_about_30_percent_dev(runs):
    labels, _ = runs["a"]
    dev = sum(l["split"] == "dev" for l in labels) / len(labels)
    assert 0.2 < dev < 0.4


def test_real_renderers_are_deterministic():
    pdf = inputs.letter_pdf("A Sender", {"name": "Buyer"}, "Subject", "Body text " * 20, "June 2016")
    assert inputs._visual(pdf, "image_png", "k") == inputs._visual(pdf, "image_png", "k")
    assert inputs._visual(pdf, "pdf_scanned", "k") == inputs._visual(pdf, "pdf_scanned", "k")
    assert inputs._xlsx([["Total", Decimal("1.50")]]) == inputs._xlsx([["Total", Decimal("1.50")]])
    for fmt in ("audio_wav", "audio_ogg"):
        assert inputs.speech("PO 2073 is stuck at dock 3", fmt, "k") == inputs.speech("PO 2073 is stuck at dock 3", fmt, "k")
