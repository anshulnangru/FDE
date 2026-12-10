"""OFAC SDN sanctions list: file reader (entity rows only) and the screener built from the copy in the app DB."""

import csv
from pathlib import Path

LIST = "OFAC SDN"


def load_sdn_entities(path: Path) -> list[str]:
    """Entity names from SDN.CSV (column 3 == '-0-'); individuals are never used, so no personal data is loaded."""
    with open(path, newline="", encoding="latin-1") as fh:
        return [r[1] for r in csv.reader(fh) if len(r) > 3 and r[2].strip() == "-0-"]
