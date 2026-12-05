"""Plain data types shared by the loader, the engine and the reports.

All hour quantities are `decimal.Decimal`. Floats never enter the arithmetic: TOML floats are
converted through `str()` so `3.08` becomes `Decimal("3.08")`, not its binary approximation.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_UP, Decimal
from fractions import Fraction

ZERO = Decimal(0)
ONE = Decimal(1)

METHODS = ("per_period", "per_hour", "front_load", "monthly")
YEAR_BASES = ("calendar", "anniversary")
FREQUENCIES = ("weekly", "biweekly", "semimonthly", "monthly")
STATUSES = ("full_time", "part_time")
ROUNDING_MODES = {"half_up": ROUND_HALF_UP, "half_even": ROUND_HALF_EVEN, "down": ROUND_DOWN, "up": ROUND_UP}


def round_to(value: Decimal | Fraction, increment: Decimal, mode: str) -> Decimal:
    """Round an exact amount to a multiple of `increment` (0.01, 0.25, 0.0001, ...).

    Accrual math is done in exact fractions (160/12 stays 40/3), so the only rounding is this step,
    applied once per ledger line. Modes: half_up and up round away from zero, down toward zero."""
    q = Fraction(value) / Fraction(increment)
    sign, q = (-1 if q < 0 else 1), abs(q)
    whole, rest = divmod(q.numerator, q.denominator)
    if mode == "down" or rest == 0:
        n = whole
    elif mode == "up":
        n = whole + 1
    elif mode == "half_up":
        n = whole + (2 * rest >= q.denominator)
    elif mode == "half_even":
        n = whole + (2 * rest > q.denominator or (2 * rest == q.denominator and whole % 2 == 1))
    else:
        raise ValueError(f"unknown rounding mode {mode!r}")
    return Decimal(sign * n) * increment


def to_decimal(value: Fraction, places: str = "0.000001") -> Decimal:
    """Display helper for an exact fraction; never used for posting."""
    return (Decimal(value.numerator) / Decimal(value.denominator)).quantize(Decimal(places))


def fmt_hours(value: Decimal) -> str:
    """Up to 4 decimals, at least 2: 3 -> '3.00', 3.0769 -> '3.0769'."""
    s = format(value.quantize(Decimal("0.0001")), "f")
    whole, _, frac = s.partition(".")
    frac = frac.rstrip("0").ljust(2, "0")
    return f"{whole}.{frac}"


def money(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class Tier:
    min_months: int
    hours: Decimal | None = None
    annual_hours: Decimal | None = None
    effective_from: date | None = None
    effective_to: date | None = None
    label: str = ""

    @property
    def name(self) -> str:
        if self.label:
            return self.label
        years, months = divmod(self.min_months, 12)
        base = f">={years}y" if not months else f">={self.min_months}m"
        if self.effective_from or self.effective_to:
            base += f" [{self.effective_from or '...'}..{self.effective_to or '...'}]"
        return base

    def in_window(self, d: date) -> bool:
        return (self.effective_from is None or d >= self.effective_from) and (self.effective_to is None or d <= self.effective_to)


@dataclass(frozen=True)
class BucketPolicy:
    name: str
    method: str
    tiers: tuple[Tier, ...]
    year_basis: str = "calendar"
    waiting_period_days: int = 0
    use_after_days: int = 0
    cap: Decimal | None = None
    carryover_max: Decimal | None = None
    annual_accrual_max: Decimal | None = None
    negative_floor: Decimal = ZERO
    payout_on_termination: bool = False
    rounding_increment: Decimal = Decimal("0.01")
    rounding_mode: str = "half_up"
    prorate_part_time: bool = True
    prorate_first_year: bool = True
    per_hours: Decimal | None = None
    description: str = ""


@dataclass(frozen=True)
class PolicyGroup:
    name: str
    buckets: dict[str, BucketPolicy]
    full_time_hours: Decimal = Decimal(40)
    description: str = ""


@dataclass(frozen=True)
class Payroll:
    weekly_anchor: date = date(2025, 1, 3)
    biweekly_anchor: date = date(2025, 1, 3)


@dataclass(frozen=True)
class PolicySet:
    payroll: Payroll
    groups: dict[str, PolicyGroup]


@dataclass(frozen=True)
class Employee:
    employee_id: str
    hire_date: date
    pay_frequency: str
    policy_group: str
    status: str = "full_time"
    scheduled_hours: Decimal = Decimal(40)
    termination_date: date | None = None
    pay_rate: Decimal = ZERO
    name: str = ""


@dataclass(frozen=True)
class LeaveRow:
    employee_id: str
    bucket: str
    date: date
    hours: Decimal
    status: str = "approved"
    note: str = ""


@dataclass(frozen=True)
class Adjustment:
    employee_id: str
    bucket: str
    date: date
    hours: Decimal
    note: str = ""


@dataclass(frozen=True)
class HoursRow:
    employee_id: str
    period_end: date
    hours_worked: Decimal


@dataclass
class LedgerLine:
    date: date
    employee_id: str
    bucket: str
    kind: str  # accrual | grant | usage | adjustment | carryover_forfeit | payout | termination
    hours: Decimal
    balance: Decimal
    rule: str
    explanation: str
    lost: Decimal = ZERO  # hours not credited because of a cap or annual limit
    flags: list[str] = field(default_factory=list)
