"""AP policy constants and exception codes. Source of truth: data/policy/ap_policy.md."""

from decimal import Decimal

from core.models import Decision, Finding, Severity

PRICE_TOLERANCE = Decimal("0.02")  # §3.1
MONEY_TOLERANCE = Decimal("0.01")  # §3.3
DEFAULT_TAX_RATE = Decimal("0.15")  # §3.3
SANCTIONS_SIMILARITY = 85  # §4, percent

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
}


def finding(code: str, message: str, **evidence) -> Finding:
    return Finding(code=code, severity=CODES[code], message=message, evidence=evidence)


def decide(findings) -> Decision:
    """§2: any hard -> reject, any soft -> hold, none -> approve."""
    severities = {f.severity for f in findings}
    if Severity.HARD in severities:
        return Decision.REJECT
    return Decision.HOLD if severities else Decision.APPROVE
