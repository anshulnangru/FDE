"""AP policy constants and exception codes. Source of truth: data/policy/ap_policy.md."""

from decimal import Decimal

from core.models import Decision, Finding, Severity

PRICE_TOLERANCE = Decimal("0.02")  # §3.1
MONEY_TOLERANCE = Decimal("0.01")  # §3.3
DEFAULT_TAX_RATE = Decimal("0.15")  # §3.3
SANCTIONS_SIMILARITY = 85  # §4, percent
LINK_SIMILARITY = 95  # percent: an invoice line description must match one PO/contract item this closely
CONFIDENCE_MIN = 0.80  # §3.1: extracted fields read with less confidence are treated as missing (hold)

CODES: dict[str, Severity] = {
    "DUPLICATE_EXACT": Severity.HARD,
    "SANCTIONS_HIT": Severity.HARD,
    "DUPLICATE_SUSPECT": Severity.SOFT,
    "SANCTIONS_POSSIBLE": Severity.SOFT,
    "UNKNOWN_SUPPLIER": Severity.SOFT,
    "NO_PO": Severity.SOFT,
    "QTY_OVER_RECEIVED": Severity.SOFT,
    "PRICE_OVER_CONTRACT": Severity.SOFT,
    "ARITHMETIC_ERROR": Severity.SOFT,
    "CONTRACT_EXPIRED": Severity.SOFT,
    "PAYMENT_TERMS_MISMATCH": Severity.SOFT,
    "BANK_DETAILS_CHANGED": Severity.SOFT,
    "SUSPICIOUS_CONTENT": Severity.SOFT,
    "MISSING_DATA": Severity.SOFT,  # §1.1 fail closed
    "REFERENCE_UNAVAILABLE": Severity.SOFT,  # §1.1: a check that could not run is reported as not performed, never passed
    # Added with the case workflows (platform v3). Risk flags only: they never claim a document is genuine or forged.
    "DOCUMENT_TAMPER_RISK": Severity.SOFT,   # file metadata suggests editing after creation
    "ORIGINAL_NOT_FOUND": Severity.SOFT,     # a credit note / return names an invoice we cannot find
    "RETURN_QTY_OVER_RECEIVED": Severity.SOFT,  # returning more than the PO line received
}


def finding(code: str, message: str, **evidence) -> Finding:
    return Finding(code=code, severity=CODES[code], message=message, evidence=evidence)


def decide(findings) -> Decision:
    """§2: any hard -> reject, any soft -> hold, none -> approve."""
    severities = {f.severity for f in findings}
    if Severity.HARD in severities:
        return Decision.REJECT
    return Decision.HOLD if severities else Decision.APPROVE
