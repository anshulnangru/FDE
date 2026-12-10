"""data/reference/manifest.yaml: where each reference file came from and its `as_of` date."""

from functools import lru_cache
from pathlib import Path

import yaml


@lru_cache(maxsize=4)
def _entries(manifest: str) -> dict[str, dict]:
    try:
        return {str(Path(e["path"])): e for e in yaml.safe_load(Path(manifest).read_text()) or []}
    except (OSError, yaml.YAMLError):
        return {}


def as_of(manifest: str, path: str | Path) -> str | None:
    """The as_of date for a reference file from the main manifest, else from a `reference_manifest.yaml` beside the
    file (written by whatever produced it). None when neither lists it: shown as unknown, never as today."""
    for m in (manifest, str(Path(path).parent / "reference_manifest.yaml")):
        e = _entries(m).get(str(Path(path)))
        if e and e.get("as_of"):
            return str(e["as_of"])
    return None
