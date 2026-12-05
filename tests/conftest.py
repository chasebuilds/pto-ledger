from __future__ import annotations

from datetime import date
from decimal import Decimal

from pto_ledger.engine import build_ledger
from pto_ledger.models import BucketPolicy, Employee, Payroll, PolicyGroup, Tier

D = Decimal
# Biweekly periods end on 2025-01-03 + 14k: ... 2025-01-03, 01-17, 01-31, 02-14 ...
PAYROLL = Payroll(weekly_anchor=date(2025, 1, 3), biweekly_anchor=date(2025, 1, 3))


def bucket(method="per_period", tiers=None, **kw) -> BucketPolicy:
    return BucketPolicy(name=kw.pop("name", "vac"), method=method, tiers=tuple(tiers or [Tier(0, hours=D(4))]), **kw)


FORTY, TWENTY = D(40), D(20)


def emp(hire, freq="biweekly", term=None, status="full_time", sched=FORTY, rate=TWENTY) -> Employee:
    return Employee("E1", hire, freq, "g", status, sched, term, rate, "Employee 0001")


def run(b: BucketPolicy, e: Employee, through, hours=(), leaves=(), adjustments=(), payroll=PAYROLL):
    group = PolicyGroup("g", {b.name: b}, D(40))
    return build_ledger(e, group, payroll, through, list(hours), list(leaves), list(adjustments))


def kinds(res, kind):
    return [ln for ln in res.lines if ln.kind == kind]
