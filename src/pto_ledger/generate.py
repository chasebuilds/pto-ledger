"""Synthetic example data. Every person is invented: ids like E0042 and names like "Employee 0042"."""

from __future__ import annotations

import random
from datetime import date, timedelta
from decimal import Decimal
from importlib import resources
from pathlib import Path

from pto_ledger.dataio import write_csv
from pto_ledger.dates import DAY, period_containing
from pto_ledger.policy import parse_policy

SAMPLE_POLICY = "sample_policies.toml"
LEAVE_COLS = ["employee_id", "bucket", "date", "hours", "status", "note"]


def sample_policy_text() -> str:
    return resources.files("pto_ledger").joinpath("templates", SAMPLE_POLICY).read_text(encoding="utf-8")


def _rand_date(rng: random.Random, lo: date, hi: date) -> date:
    return lo + timedelta(days=rng.randint(0, (hi - lo).days))


def _weekday_on_or_after(d: date) -> date:
    while d.weekday() >= 5:
        d += DAY
    return d


def generate(out: str | Path, employees: int = 24, seed: int = 7, end: date = date(2026, 11, 30), keep_overdrafts: int = 2) -> dict[str, int]:
    import tomllib

    rng = random.Random(seed)
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    text = sample_policy_text()
    policy, _ = parse_policy(tomllib.loads(text))
    (out / "policies.toml").write_text(text, encoding="utf-8", newline="\n")

    roster, hours, leave, adj = [], [], [], []
    for i in range(1, employees + 1):
        eid, name = f"E{i:04d}", f"Employee {i:04d}"
        group = "office" if rng.random() < 0.6 else "field"
        freq = rng.choice(["biweekly", "biweekly", "semimonthly"]) if group == "office" else "weekly"
        part = rng.random() < 0.25
        sched = Decimal(rng.choice([20, 24, 30])) if part else Decimal(40)
        hire = _rand_date(rng, date(2017, 1, 1), date(2026, 9, 1))
        term = None
        if rng.random() < 0.15 and hire < date(2026, 6, 1):
            term = _rand_date(rng, max(hire + timedelta(days=90), date(2025, 1, 1)), date(2026, 11, 15))
        rate = Decimal(rng.randint(1800, 5500)) / 100
        roster.append({"employee_id": eid, "name": name, "hire_date": hire, "termination_date": term,
                       "status": "part_time" if part else "full_time", "scheduled_hours": sched, "pay_frequency": freq,
                       "policy_group": group, "pay_rate": rate})
        last = min(end, term) if term else end
        buckets = policy.groups[group].buckets
        if any(b.method == "per_hour" for b in buckets.values()):
            p = period_containing(freq, hire, policy.payroll)
            while p.end <= end and p.start <= last:
                days = (min(p.end, last) - max(p.start, hire)).days + 1
                worked = sched * days / 7 * Decimal(rng.randint(85, 110)) / 100
                hours.append({"employee_id": eid, "period_end": p.end, "hours_worked": (worked * 4).quantize(Decimal(1)) / 4})
                p = period_containing(freq, p.end + DAY, policy.payroll)
        # leave: a per-person habit, so some people save up and hit caps
        habit = rng.choice([0.15, 0.5, 0.8, 0.95])
        fte = sched / 40
        yearly = {"vacation": 80, "sick": 40, "floating_holiday": 16}
        for bucket in buckets:
            days_per_year = float(yearly[bucket] * fte * Decimal(str(habit))) / 8
            d = hire + timedelta(days=120)
            while d <= last:
                if rng.random() < days_per_year / 365:
                    day = _weekday_on_or_after(d)
                    if day <= last:
                        h = (Decimal(8) * fte).quantize(Decimal("0.25"))
                        leave.append({"employee_id": eid, "bucket": bucket, "date": day, "hours": h, "status": "approved", "note": ""})
                d += DAY
        if term is None and rng.random() < 0.35:
            day = _weekday_on_or_after(_rand_date(rng, date(2026, 12, 7), date(2027, 3, 26)))
            leave.append({"employee_id": eid, "bucket": "vacation", "date": day, "hours": Decimal(rng.choice([8, 16, 24, 40])),
                          "status": "pending", "note": "requested"})
    for r in rng.sample(roster, k=min(3, len(roster))):
        when = max(r["hire_date"], date(2025, 3, 31))
        if r["termination_date"] is None or r["termination_date"] > when:
            adj.append({"employee_id": r["employee_id"], "bucket": "vacation", "date": when, "hours": Decimal(rng.choice([4, -4, 8])),
                        "note": "correction from prior payroll system"})
    leave.sort(key=lambda r: (r["employee_id"], r["date"]))
    write_csv(out / "roster.csv", roster, ["employee_id", "name", "hire_date", "termination_date", "status", "scheduled_hours",
                                           "pay_frequency", "policy_group", "pay_rate"])
    write_csv(out / "hours.csv", hours, ["employee_id", "period_end", "hours_worked"])
    write_csv(out / "adjustments.csv", adj, ["employee_id", "bucket", "date", "hours", "note"])
    write_csv(out / "leave.csv", leave, LEAVE_COLS)
    # Random leave can overdraw a balance. Keep a couple of overdrafts so the flags report has something
    # to show, and drop the rest: removing leave only raises later balances, so one pass is enough.
    from pto_ledger.reports import load_dataset

    ds = load_dataset(out)
    bad = []
    for e in ds.roster:
        for ln in ds.ledger(e, end).lines:
            if ln.kind == "usage" and "exceeds_negative_allowance" in ln.flags:
                bad.append((ln.employee_id, ln.bucket, ln.date))
    drop = set(bad[keep_overdrafts:])
    leave = [r for r in leave if r["status"] != "approved" or (r["employee_id"], r["bucket"], r["date"]) not in drop]
    write_csv(out / "leave.csv", leave, LEAVE_COLS)
    return {"employees": len(roster), "hours_rows": len(hours), "leave_rows": len(leave), "adjustments": len(adj)}
