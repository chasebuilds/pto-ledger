"""Calendar arithmetic: months, tenure, policy years and pay periods."""

from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import NamedTuple

from pto_ledger.models import Payroll

DAY = timedelta(days=1)
FIXED_LENGTH = {"weekly": 7, "biweekly": 14}


def end_of_month(y: int, m: int) -> date:
    return date(y, m, calendar.monthrange(y, m)[1])


def add_months(d: date, n: int) -> date:
    """Same day n months later, clamped to the month end (Jan 31 + 1 month = Feb 28 or 29)."""
    y, m = divmod(d.month - 1 + n, 12)
    y += d.year
    m += 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def tenure_months(hire: date, d: date) -> int:
    """Completed months of service on `d` (-1 before hire). Month n starts on add_months(hire, n)."""
    if d < hire:
        return -1
    m = (d.year - hire.year) * 12 + d.month - hire.month
    while m > 0 and add_months(hire, m) > d:
        m -= 1
    return m


def year_start_on_or_before(basis: str, hire: date, d: date) -> date:
    if basis == "calendar":
        return date(d.year, 1, 1)
    return add_months(hire, 12 * (tenure_months(hire, d) // 12))


def next_year_start(basis: str, hire: date, d: date) -> date:
    """First policy-year start strictly after `d`."""
    if basis == "calendar":
        return date(d.year + 1, 1, 1)
    return add_months(hire, 12 * (tenure_months(hire, d) // 12 + 1))


def year_starts(basis: str, hire: date, after: date, upto: date) -> list[date]:
    """Policy-year starts in (after, upto]."""
    out = []
    ys = next_year_start(basis, hire, after)
    while ys <= upto:
        out.append(ys)
        ys = next_year_start(basis, hire, ys)
    return out


class Period(NamedTuple):
    start: date
    end: date

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def _anchor(freq: str, payroll: Payroll) -> date:
    return payroll.weekly_anchor if freq == "weekly" else payroll.biweekly_anchor


def period_containing(freq: str, d: date, payroll: Payroll) -> Period:
    """The pay period holding `d`. Weekly and biweekly periods end on the anchor date plus k*7 or k*14 days;
    semimonthly periods are the 1st-15th and 16th-month end; monthly periods are calendar months."""
    if freq in FIXED_LENGTH:
        length = FIXED_LENGTH[freq]
        offset = (d - _anchor(freq, payroll)).days
        end = _anchor(freq, payroll) + timedelta(days=-(-offset // length) * length)
        return Period(end - timedelta(days=length - 1), end)
    if freq == "semimonthly":
        if d.day <= 15:
            return Period(date(d.year, d.month, 1), date(d.year, d.month, 15))
        return Period(date(d.year, d.month, 16), end_of_month(d.year, d.month))
    if freq == "monthly":
        return Period(date(d.year, d.month, 1), end_of_month(d.year, d.month))
    raise ValueError(f"unknown pay frequency {freq!r}")


def pay_dates_in_year(freq: str, year: int, payroll: Payroll) -> int:
    """Number of period end dates that fall in a calendar year (26 or 27 for biweekly)."""
    n = 0
    p = period_containing(freq, date(year, 1, 1), payroll)
    while p.end.year <= year:
        if p.end.year == year:
            n += 1
        p = period_containing(freq, p.end + DAY, payroll)
    return n
