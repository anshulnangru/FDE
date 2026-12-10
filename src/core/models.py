"""Canonical data model (PLAN.md §4.2). Everything an extractor produces passes through these types,
so bad input is rejected at the boundary. Money is Decimal, never float. Optional fields may be
missing after extraction; the engine treats missing data as a reason to hold (fail closed)."""

from datetime import date
from decimal import Decimal
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Bank(Strict):
    account_name: str | None = None
    number: str | None = None
    swift: str | None = None


def last4(number) -> str:
    """How an account number is shown anywhere outside the bank check: every digit but the last 4 starred."""
    n = str(number or "")
    return "*" * max(0, len(n) - 4) + n[-4:]


class Line(Strict):
    description: str
    qty: Decimal = Field(ge=0)
    unit_price: Decimal = Field(ge=0)
    amount: Decimal | None = None
    po_line_id: int | None = None
    stock_item_id: int | None = None

    @field_validator("qty", "unit_price", "amount", mode="before")
    @classmethod
    def no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("money and quantities must be str/int/Decimal, not float")
        return v


class Invoice(Strict):
    supplier_name: str | None = None
    invoice_number: str | None = None
    invoice_date: date | None = None
    po_ref: int | None = None
    payment_terms_days: int | None = Field(default=None, ge=0)
    currency: str | None = "USD"
    tax_rate: Decimal | None = None
    net: Decimal | None = None
    tax: Decimal | None = None
    total: Decimal | None = None
    bank: Bank | None = None
    lines: tuple[Line, ...] = ()
    text: str = ""  # full document text, scanned for instructions aimed at automation

    @field_validator("tax_rate", "net", "tax", "total", mode="before")
    @classmethod
    def no_floats(cls, v):
        if isinstance(v, float):
            raise ValueError("money must be str/int/Decimal, not float")
        return v


class Severity(StrEnum):
    HARD = "hard"
    SOFT = "soft"


class Decision(StrEnum):
    APPROVE = "approve"
    HOLD = "hold"
    REJECT = "reject"


class Finding(Strict):
    code: str
    severity: Severity
    message: str
    evidence: dict = {}


class Assessment(Strict):
    decision: Decision
    supplier_id: str | None
    findings: tuple[Finding, ...]

    @property
    def codes(self) -> set[str]:
        return {f.code for f in self.findings}
