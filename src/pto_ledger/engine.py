"""Event-driven ledger: one ordered stream of events per employee per bucket.

Order of events on the same day (documented in the README):
  0 rollover   start of a policy year: carryover limit applied, annual accrual counter reset
  1 grant      front-load grant (full on a year start, prorated on a mid-year eligibility date)
  2 adjustment manual correction from adjustments.csv
  3 usage      leave taken
  4 accrual    per-period, per-hour or monthly accrual posted on the period end (or the termination date)
  5 termination payout of a positive balance when the policy pays out, else a zero line

Accrual for a period is day-weighted: each eligible day contributes (tier rate on that day) / (days in the
period). Days before eligibility (hire + waiting period), after termination, and in no tier contribute 0.
The engine does not walk the days: it splits the period at the dates where anything can change (tier
anniversaries, tier effective dates, eligibility, termination) and multiplies. The day-by-day walk lives in
`simulate.py` and is used only to cross-check this file.
"""

from __future__ import annotations

import decimal
from dataclasses import dataclass, field
from datetime import date, timedelta
from fractions import Fraction

from pto_ledger.dates import (
    DAY,
    add_months,
    next_year_start,
    pay_dates_in_year,
    period_containing,
    tenure_months,
    year_start_on_or_before,
    year_starts,
)
from pto_ledger.models import (
    ZERO,
    Adjustment,
    BucketPolicy,
    Employee,
    HoursRow,
    LeaveRow,
    LedgerLine,
    Payroll,
    PolicyGroup,
    Tier,
    fmt_hours,
    money,
    round_to,
    to_decimal,
)

H = fmt_hours
F1 = Fraction(1)


def _h(fr: Fraction) -> str:
    return fmt_hours(to_decimal(fr, "0.0001"))


def select_tier(tiers: tuple[Tier, ...], hire: date, d: date) -> Tier | None:
    """Tier in force on `d`: inside its effective window, enough service, and the highest min_months wins."""
    months = tenure_months(hire, d)
    best = None
    for t in tiers:
        if t.min_months <= months and t.in_window(d) and (
            best is None or (t.min_months, t.effective_from or date.min) > (best.min_months, best.effective_from or date.min)
        ):
            best = t
    return best


def fte_for(emp: Employee, group: PolicyGroup, b: BucketPolicy) -> Fraction:
    if b.method == "per_hour" or not b.prorate_part_time or emp.status != "part_time":
        return F1
    return min(F1, Fraction(emp.scheduled_hours) / Fraction(group.full_time_hours))


@dataclass
class Result:
    employee: Employee
    lines: list[LedgerLine] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    def balance(self, bucket: str, on: date | None = None) -> decimal.Decimal:
        bal = ZERO
        for ln in self.lines:
            if ln.bucket == bucket and (on is None or ln.date <= on):
                bal = ln.balance
        return bal


def _freq(b: BucketPolicy, emp: Employee) -> str:
    return "monthly" if b.method == "monthly" else emp.pay_frequency


def _unit(b: BucketPolicy, t: Tier, freq: str, nominal_end: date, payroll: Payroll) -> Fraction:
    if t.hours is not None:
        return Fraction(t.hours)
    if b.method == "monthly":
        return Fraction(t.annual_hours) / 12
    return Fraction(t.annual_hours) / pay_dates_in_year(freq, nominal_end.year, payroll)


class _Bucket:
    def __init__(self, emp: Employee, group: PolicyGroup, b: BucketPolicy, payroll: Payroll, through: date):
        self.emp, self.group, self.b, self.payroll, self.through = emp, group, b, payroll, through
        self.elig = emp.hire_date + timedelta(days=b.waiting_period_days)
        self.term = emp.termination_date
        self.stop = min(through, self.term) if self.term else through
        self.fte = fte_for(emp, group, b)
        self.balance = ZERO
        self.accrued_year = ZERO
        self.lines: list[LedgerLine] = []

    # posting helpers -------------------------------------------------------
    def post(self, d, kind, hours, rule, text, lost=ZERO, flags=None):
        self.balance += hours
        self.lines.append(LedgerLine(d, self.emp.employee_id, self.b.name, kind, hours, self.balance, rule, text, lost, flags or []))

    def credit(self, d, kind, raw, rule, text):
        """Round, then apply the annual accrual limit, then the balance cap. Explain each step that bites."""
        b = self.b
        rounded = round_to(raw, b.rounding_increment, b.rounding_mode)
        amount = rounded
        notes = [f"rounded to {b.rounding_increment} {b.rounding_mode} = {H(rounded)}"]
        if b.annual_accrual_max is not None:
            room = max(ZERO, b.annual_accrual_max - self.accrued_year)
            if amount > room:
                notes.append(f"annual accrual limit {H(b.annual_accrual_max)}h with {H(self.accrued_year)}h already accrued this year leaves {H(room)}h")
                amount = room
        if b.cap is not None:
            room = max(ZERO, b.cap - self.balance)
            if amount > room:
                notes.append(f"cap {H(b.cap)}h with balance {H(self.balance)}h leaves {H(room)}h" + (" (accrual stopped)" if room == 0 else ""))
                amount = room
        self.accrued_year += amount
        flags = ["capped"] if amount < rounded else []
        self.post(d, kind, amount, rule, f"{text}; {'; '.join(notes)}; credited {H(amount)}h", rounded - amount, flags)

    # events ----------------------------------------------------------------
    def rollover(self, d):
        b = self.b
        self.accrued_year = ZERO
        if b.carryover_max is not None and self.balance > b.carryover_max:
            excess = self.balance - b.carryover_max
            label = "use-it-or-lose-it (carryover 0)" if b.carryover_max == 0 else f"carryover limit {H(b.carryover_max)}h"
            self.post(d, "carryover_forfeit", -excess, f"{b.name}/year_end/{b.year_basis}",
                      f"{b.year_basis} year starts {d}: {label}; {H(self.balance)}h on hand, {H(excess)}h forfeited")

    def grant(self, d, fraction, frac_text):
        b, t = self.b, select_tier(self.b.tiers, self.emp.hire_date, d)
        if t is None:
            return
        value = t.hours if t.hours is not None else t.annual_hours
        raw = Fraction(value) * self.fte * fraction
        fte = f" x FTE {to_decimal(self.fte, '0.0001').normalize()}" if self.fte != F1 else ""
        self.credit(d, "grant", raw, f"{b.name}/front_load/tier:{t.name}",
                    f"front-load grant, tier {t.name} {H(value)}h/year{fte}{frac_text} = {to_decimal(raw)}")

    def segments(self, start: date, end: date):
        hire = self.emp.hire_date
        cuts = {start, end + DAY, self.elig}
        if self.term:
            cuts.add(self.term + DAY)
        for t in self.b.tiers:
            cuts.add(add_months(hire, t.min_months))
            if t.effective_from:
                cuts.add(t.effective_from)
            if t.effective_to:
                cuts.add(t.effective_to + DAY)
        pts = sorted(c for c in cuts if start <= c <= end + DAY)
        for a, z in zip(pts, pts[1:], strict=False):
            if a < self.elig or (self.term and a > self.term) or a < hire:
                continue
            t = select_tier(self.b.tiers, hire, a)
            if t is not None:
                yield t, (z - a).days

    def accrue(self, post_date: date, start: date, end: date, hours_worked):
        b, freq = self.b, _freq(self.b, self.emp)
        length = (end - start).days + 1
        segs = list(self.segments(start, end))
        total = sum((_unit(b, t, freq, end, self.payroll) * n for t, n in segs), Fraction(0))
        if total <= 0:
            return
        parts = " + ".join(f"tier {t.name} {_h(_unit(b, t, freq, end, self.payroll))}h x {n}d" for t, n in segs)
        unit_note = ""
        if any(t.annual_hours is not None for t, _ in segs):
            n_per = 12 if b.method == "monthly" else pay_dates_in_year(freq, end.year, self.payroll)
            unit_note = f" (annual_hours / {n_per} periods in {end.year})"
        if b.method == "per_hour":
            if not hours_worked:
                return
            raw = Fraction(hours_worked) * total / length / Fraction(b.per_hours)
            text = f"per_hour: {H(hours_worked)}h worked x ({parts}) / {length}d / {H(b.per_hours)}h = {to_decimal(raw)}"
        else:
            raw = total / length * self.fte
            fte = f" x FTE {to_decimal(self.fte, '0.0001').normalize()}" if self.fte != F1 else ""
            text = f"{b.method}: ({parts}) / {length}d period {start}..{end}{unit_note}{fte} = {to_decimal(raw)}"
        tiers = ",".join(dict.fromkeys(t.name for t, _ in segs))
        self.credit(post_date, "accrual", raw, f"{b.name}/{b.method}/tier:{tiers}", text)

    def usage(self, row: LeaveRow):
        b, flags = self.b, []
        after = self.balance - row.hours
        if after < b.negative_floor:
            flags.append("exceeds_negative_allowance")
        if row.date < self.emp.hire_date + timedelta(days=b.use_after_days):
            flags.append("before_use_after_days")
        note = f" ({row.note})" if row.note else ""
        floor = f"negative floor {H(b.negative_floor)}h" + (" BREACHED" if "exceeds_negative_allowance" in flags else " ok")
        self.post(row.date, "usage", -row.hours, f"{b.name}/usage/{row.status}", f"{row.status} leave {H(row.hours)}h{note}; {floor}", flags=flags)

    def adjust(self, a: Adjustment):
        self.post(a.date, "adjustment", a.hours, f"{self.b.name}/adjustment", f"manual adjustment {H(a.hours)}h" + (f": {a.note}" if a.note else ""))

    def terminate(self, d):
        b = self.b
        if b.payout_on_termination and self.balance > 0:
            amount = self.balance
            self.post(d, "payout", -amount, f"{b.name}/termination/payout",
                      f"terminated {d}; payout_on_termination = true; {H(amount)}h x rate {self.emp.pay_rate} = ${money(amount * self.emp.pay_rate)}")
        else:
            why = "balance is negative, nothing to pay" if self.balance < 0 else (
                "payout_on_termination = false, balance left as is" if not b.payout_on_termination else "zero balance")
            self.post(d, "termination", ZERO, f"{b.name}/termination/no_payout", f"terminated {d}; {why}",
                      flags=["negative_at_termination"] if self.balance < 0 else [])


def build_bucket(emp: Employee, group: PolicyGroup, b: BucketPolicy, payroll: Payroll, through: date,
                 hours: list[HoursRow], leaves: list[LeaveRow], adjustments: list[Adjustment],
                 assume_scheduled_after: date | None = None) -> list[LedgerLine]:
    st = _Bucket(emp, group, b, payroll, through)
    hire = emp.hire_date
    events: list[tuple] = []
    for ys in year_starts(b.year_basis, hire, hire, st.stop):
        events.append((ys, 0, st.rollover, (ys,)))
    if b.method == "front_load":
        grants = [ys for ys in [hire, *year_starts(b.year_basis, hire, hire, st.stop)]
                  if ys >= st.elig and ys == year_start_on_or_before(b.year_basis, hire, ys)]
        for ys in grants:
            events.append((ys, 1, st.grant, (ys, F1, "")))
        if st.elig <= st.stop and st.elig not in grants:
            y0 = year_start_on_or_before(b.year_basis, hire, st.elig)
            y1 = next_year_start(b.year_basis, hire, st.elig)
            left, size = (y1 - st.elig).days, (y1 - y0).days
            if b.prorate_first_year:
                events.append((st.elig, 1, st.grant, (st.elig, Fraction(left, size), f" x {left}/{size} days left in the year")))
            else:
                events.append((st.elig, 1, st.grant, (st.elig, F1, " (prorate_first_year = false)")))
    for a in adjustments:
        if hire <= a.date <= st.stop:
            events.append((a.date, 2, st.adjust, (a,)))
    for row in leaves:
        if hire <= row.date <= st.stop:
            events.append((row.date, 3, st.usage, (row,)))
    if b.method != "front_load":
        freq = _freq(b, emp)
        by_period: dict[date, decimal.Decimal] = {}
        if b.method == "per_hour":
            for r in hours:
                end = period_containing(freq, r.period_end, payroll).end
                by_period[end] = by_period.get(end, ZERO) + r.hours_worked
        p = period_containing(freq, hire, payroll)
        while p.start <= st.stop:
            post = min(p.end, st.term) if st.term else p.end
            if post > through:
                break
            worked = by_period.get(p.end)
            if worked is None and b.method == "per_hour" and assume_scheduled_after and p.end > assume_scheduled_after:
                worked = emp.scheduled_hours * p.days / 7
            events.append((post, 4, st.accrue, (post, p.start, p.end, worked)))
            p = period_containing(freq, p.end + DAY, payroll)
    if st.term and st.term <= through:
        events.append((st.term, 5, st.terminate, (st.term,)))
    events.sort(key=lambda e: (e[0], e[1]))
    for _, _, fn, args in events:
        fn(*args)
    return st.lines


def build_ledger(emp: Employee, group: PolicyGroup, payroll: Payroll, through: date, hours: list[HoursRow] = (),
                 leaves: list[LeaveRow] = (), adjustments: list[Adjustment] = (), assume_scheduled_after: date | None = None,
                 include_pending: bool = False) -> Result:
    res = Result(emp)
    stop = min(through, emp.termination_date) if emp.termination_date else through
    for row in leaves:
        if row.bucket not in group.buckets:
            res.warnings.append(f"{emp.employee_id}: leave on {row.date} uses unknown bucket {row.bucket!r}; ignored")
        elif row.status == "approved" and not (emp.hire_date <= row.date <= stop) and row.date <= through:
            res.warnings.append(f"{emp.employee_id}: leave on {row.date} is outside employment; ignored")
    for name, b in group.buckets.items():
        used = [r for r in leaves if r.bucket == name and (r.status == "approved" or (include_pending and r.status == "pending"))]
        adj = [a for a in adjustments if a.bucket == name]
        res.lines.extend(build_bucket(emp, group, b, payroll, through, list(hours), used, adj, assume_scheduled_after))
    order = {n: i for i, n in enumerate(group.buckets)}
    res.lines.sort(key=lambda ln: (ln.date, order[ln.bucket]))
    return res
