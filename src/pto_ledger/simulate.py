"""Independent day-by-day simulator, used only by `pto-ledger eval` to cross-check `engine.py`.

It shares the policy and employee data classes with the engine but none of its date or accrual code:
it walks every calendar day, asks "is today a year start? a pay date? eligible?" with its own small
helpers, and adds each eligible day's rate into a running numerator. If both implementations agree on
hundreds of random policies, the engine's interval arithmetic is at least consistent with the plain
reading of the rules. It does not prove that the rules are the right ones.
"""

from __future__ import annotations

import calendar
import math
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction as Q

from pto_ledger.models import Adjustment, BucketPolicy, Employee, HoursRow, LeaveRow, Payroll, PolicyGroup

D = Decimal
ONE_DAY = timedelta(days=1)


def _last_day(d: date) -> bool:
    return d.day == calendar.monthrange(d.year, d.month)[1]


def _months_served(hire: date, d: date) -> int:
    """Whole months from hire to d; a month-end date counts as reaching a later day-of-month."""
    m = (d.year - hire.year) * 12 + (d.month - hire.month)
    if d.day < hire.day and not _last_day(d):
        m -= 1
    return m


def _rate_tier(b: BucketPolicy, hire: date, d: date):
    served = _months_served(hire, d)
    pick = None
    for t in b.tiers:
        if t.min_months > served:
            continue
        if t.effective_from is not None and d < t.effective_from:
            continue
        if t.effective_to is not None and d > t.effective_to:
            continue
        key = (t.min_months, t.effective_from or date.min)
        if pick is None or key > (pick.min_months, pick.effective_from or date.min):
            pick = t
    return pick


def _is_year_start(b: BucketPolicy, hire: date, d: date) -> bool:
    if b.year_basis == "calendar":
        return d.month == 1 and d.day == 1
    if d < hire:
        return False
    if (d.month, d.day) == (hire.month, hire.day):
        return True
    # Feb 29 hire: anniversary falls on Feb 28 in common years
    return hire.month == 2 and hire.day == 29 and d.month == 2 and d.day == 28 and not calendar.isleap(d.year)


def _is_pay_date(freq: str, d: date, payroll: Payroll) -> bool:
    if freq == "weekly":
        return (d - payroll.weekly_anchor).days % 7 == 0
    if freq == "biweekly":
        return (d - payroll.biweekly_anchor).days % 14 == 0
    if freq == "semimonthly":
        return d.day == 15 or _last_day(d)
    return _last_day(d)


def _round(x: Q, b: BucketPolicy) -> Decimal:
    """Exact amount -> multiple of the increment. Amounts reaching here are never negative."""
    units = x / Q(b.rounding_increment)
    lo = math.floor(units)
    frac = units - lo
    if b.rounding_mode == "down":
        n = lo
    elif b.rounding_mode == "up":
        n = math.ceil(units)
    elif b.rounding_mode == "half_up":
        n = lo + 1 if frac >= Q(1, 2) else lo
    else:  # half_even
        n = lo + 1 if frac > Q(1, 2) or (frac == Q(1, 2) and lo % 2) else lo
    return D(n) * b.rounding_increment


def simulate_bucket(emp: Employee, group: PolicyGroup, b: BucketPolicy, payroll: Payroll, through: date,
                    hours: list[HoursRow], leaves: list[LeaveRow], adjustments: list[Adjustment],
                    checkpoints: list[date]) -> dict[date, Decimal]:
    """Return the balance at the end of each checkpoint day (only checkpoints on or before `through`)."""
    hire, term = emp.hire_date, emp.termination_date
    elig = hire + timedelta(days=b.waiting_period_days)
    freq = "monthly" if b.method == "monthly" else emp.pay_frequency
    fte = Q(1)
    if b.method != "per_hour" and b.prorate_part_time and emp.status == "part_time":
        fte = min(Q(1), Q(emp.scheduled_hours) / Q(group.full_time_hours))
    pay_count: dict[int, int] = {}

    def pay_dates(year: int) -> int:
        if year not in pay_count:
            d, n = date(year, 1, 1), 0
            while d.year == year:
                n += _is_pay_date(freq, d, payroll)
                d += ONE_DAY
            pay_count[year] = n
        return pay_count[year]

    bal, year_acc, numer = D(0), D(0), Q(0)
    out: dict[date, Decimal] = {}
    period_end = period_len = None

    def credit(raw: Q):
        nonlocal bal, year_acc
        amt = _round(raw, b)
        if b.annual_accrual_max is not None:
            amt = min(amt, max(D(0), b.annual_accrual_max - year_acc))
        if b.cap is not None:
            amt = min(amt, max(D(0), b.cap - bal))
        bal += amt
        year_acc += amt

    d = hire
    last = min(through, term) if term else through
    while d <= last:
        # the pay period this day belongs to: walk forward to its end, backward to its start
        if period_end is None or d > period_end:
            e = d
            while not _is_pay_date(freq, e, payroll):
                e += ONE_DAY
            s = e - ONE_DAY
            while not _is_pay_date(freq, s, payroll):
                s -= ONE_DAY
            period_end, period_len = e, (e - s).days
        # 0 year rollover
        if d > hire and _is_year_start(b, hire, d):
            year_acc = D(0)
            if b.carryover_max is not None and bal > b.carryover_max:
                bal = b.carryover_max
        # 1 front-load grant
        if b.method == "front_load" and d >= elig:
            frac = None
            if _is_year_start(b, hire, d):
                frac = Q(1)
            elif d == elig:
                y0 = d
                while not (_is_year_start(b, hire, y0) or (b.year_basis == "anniversary" and y0 == hire)):
                    y0 -= ONE_DAY
                y1 = d + ONE_DAY
                while not _is_year_start(b, hire, y1):
                    y1 += ONE_DAY
                frac = Q((y1 - d).days, (y1 - y0).days) if b.prorate_first_year else Q(1)
            if frac is not None:
                t = _rate_tier(b, hire, d)
                if t is not None:
                    credit(Q(t.hours if t.hours is not None else t.annual_hours) * fte * frac)
        # 2 adjustments, 3 usage
        for a in adjustments:
            if a.date == d:
                bal += a.hours
        for r in leaves:
            if r.date == d:
                bal -= r.hours
        # 4 accrual
        if b.method != "front_load":
            if d >= elig and (term is None or d <= term):
                t = _rate_tier(b, hire, d)
                if t is not None:
                    if t.hours is not None:
                        numer += Q(t.hours)
                    elif b.method == "monthly":
                        numer += Q(t.annual_hours) / 12
                    else:
                        numer += Q(t.annual_hours) / pay_dates(period_end.year)
            if d in (period_end, term):
                if numer > 0:
                    if b.method == "per_hour":
                        start = period_end - timedelta(days=period_len - 1)
                        worked = sum((h.hours_worked for h in hours if start <= h.period_end <= period_end), D(0))
                        if worked:
                            credit(Q(worked) * numer / period_len / Q(b.per_hours))
                    else:
                        credit(numer / period_len * fte)
                numer = Q(0)
        # 5 termination
        if d == term and b.payout_on_termination and bal > 0:
            bal = D(0)
        if d in checkpoints:
            out[d] = bal
        d += ONE_DAY
    for c in checkpoints:
        if c <= through and c not in out:
            out[c] = bal if c >= hire else D(0)
    return out
