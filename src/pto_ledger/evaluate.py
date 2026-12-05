"""Differential check: event engine vs the independent day-by-day simulator on random employees and policies.

This is a consistency check between two implementations of the same written rules. Agreement means the
engine's interval arithmetic matches a plain day walk; it says nothing about whether the rules match any
law or any real employer's handbook.
"""

from __future__ import annotations

import random
import time
from contextlib import contextmanager
from datetime import date, timedelta
from decimal import Decimal

from pto_ledger.dates import DAY, period_containing
from pto_ledger.engine import build_ledger
from pto_ledger.models import (
    FREQUENCIES,
    METHODS,
    ZERO,
    Adjustment,
    BucketPolicy,
    Employee,
    HoursRow,
    LeaveRow,
    Payroll,
    PolicyGroup,
    Tier,
)
from pto_ledger.simulate import simulate_bucket

START, END = date(2023, 1, 1), date(2026, 12, 31)


def _d(rng: random.Random, lo: date, hi: date) -> date:
    return lo + timedelta(days=rng.randint(0, (hi - lo).days))


def random_bucket(rng: random.Random, name: str, method: str) -> BucketPolicy:
    tiers = []
    for _ in range(rng.randint(1, 3)):
        months = rng.choice([0, 0, 3, 6, 12, 18, 24, 36])
        lo = rng.choice([None, None, _d(rng, START, END)])
        hi = rng.choice([None, None, None, (lo or START) + timedelta(days=rng.randint(30, 600))])
        if method == "per_hour":
            amount = {"hours": Decimal(rng.choice([1, 1, 2])) * Decimal(rng.choice(["1", "0.5", "1.25"]))}
        elif method == "front_load":
            amount = {"hours": Decimal(rng.choice([8, 16, 24, 40, 80, 120]))}
        elif rng.random() < 0.5:
            amount = {"annual_hours": Decimal(rng.choice([40, 80, 96, 104, 120, 160]))}
        else:
            amount = {"hours": Decimal(rng.choice(["1.54", "3.08", "4.62", "6.67", "3.3333", "8"]))}
        tiers.append(Tier(months, effective_from=lo, effective_to=hi, **amount))
    cap = rng.choice([None, Decimal(rng.choice([24, 40, 64, 80, 120, 200]))])
    return BucketPolicy(
        name=name, method=method, tiers=tuple(tiers), year_basis=rng.choice(["calendar", "anniversary"]),
        waiting_period_days=rng.choice([0, 0, 30, 60, 90, 180]), cap=cap,
        carryover_max=rng.choice([None, Decimal(0), Decimal(rng.choice([8, 16, 40, 80]))]),
        annual_accrual_max=rng.choice([None, None, Decimal(rng.choice([24, 40, 48, 100]))]),
        negative_floor=Decimal(rng.choice([0, 0, -8, -24])), payout_on_termination=rng.random() < 0.5,
        rounding_increment=Decimal(rng.choice(["0.01", "0.25", "0.0001", "1"])),
        rounding_mode=rng.choice(["half_up", "half_even", "down", "up"]),
        prorate_part_time=rng.random() < 0.8, prorate_first_year=rng.random() < 0.8,
        per_hours=Decimal(rng.choice([20, 30, 40])) if method == "per_hour" else None,
    )


def random_case(rng: random.Random):
    payroll = Payroll(weekly_anchor=_d(rng, date(2020, 1, 1), date(2020, 1, 7)), biweekly_anchor=_d(rng, date(2020, 1, 1), date(2020, 1, 14)))
    methods = rng.sample(METHODS, k=rng.randint(1, 3))
    group = PolicyGroup("g", {f"b{i}_{m}": random_bucket(rng, f"b{i}_{m}", m) for i, m in enumerate(methods)}, Decimal(40))
    hire = _d(rng, START - timedelta(days=900), date(2026, 6, 1))
    if rng.random() < 0.1:
        hire = rng.choice([date(2024, 2, 29), date(2020, 2, 29), date(2023, 1, 31), date(2024, 12, 31)])
    term = _d(rng, hire + timedelta(days=20), END) if rng.random() < 0.3 else None
    part = rng.random() < 0.3
    emp = Employee("X", hire, rng.choice(FREQUENCIES), "g", "part_time" if part else "full_time",
                   Decimal(rng.choice([16, 20, 30])) if part else Decimal(40), term, Decimal(rng.randint(15, 60)))
    through = _d(rng, max(hire, START), END)
    hours, leaves, adjs = [], [], []
    p = period_containing(emp.pay_frequency, hire, payroll)
    while p.start <= through:
        if rng.random() < 0.95:
            hours.append(HoursRow("X", p.end, Decimal(rng.randint(0, 90)) / 2))
        p = period_containing(emp.pay_frequency, p.end + DAY, payroll)
    for name in group.buckets:
        for _ in range(rng.randint(0, 12)):
            leaves.append(LeaveRow("X", name, _d(rng, hire, through), Decimal(rng.choice([2, 4, 8, 8, 16, 40]))))
        if rng.random() < 0.2:
            adjs.append(Adjustment("X", name, _d(rng, hire, through), Decimal(rng.choice([-8, 4, 12, 50]))))
    checkpoints = sorted({through, *(c for y in range(2021, 2027) for c in (date(y, 6, 30), date(y, 12, 31)) if hire <= c <= through)})
    return group, payroll, emp, through, hours, leaves, adjs, checkpoints


def run_eval(scenarios: int = 400, seed: int = 2026) -> dict:
    rng = random.Random(seed)
    stats = {m: {"method": m, "buckets": 0, "checkpoints": 0, "mismatches": 0, "max_abs_diff": ZERO, "lines": 0} for m in METHODS}
    cap_breaks = 0
    worst = None
    t0 = time.perf_counter()
    for k in range(scenarios):
        group, payroll, emp, through, hours, leaves, adjs, checkpoints = random_case(rng)
        res = build_ledger(emp, group, payroll, through, hours, leaves, adjs)
        for name, b in group.buckets.items():
            s = stats[b.method]
            s["buckets"] += 1
            lines = [ln for ln in res.lines if ln.bucket == name]
            s["lines"] += len(lines)
            sim = simulate_bucket(emp, group, b, payroll, through, hours, [r for r in leaves if r.bucket == name],
                                  [a for a in adjs if a.bucket == name], checkpoints)
            cap_breaks += sum(1 for ln in lines if b.cap is not None and ln.kind in ("accrual", "grant") and ln.hours > 0 and ln.balance > b.cap)
            for c in checkpoints:
                eng = res.balance(name, c)
                diff = abs(eng - sim[c])
                s["checkpoints"] += 1
                if diff:
                    s["mismatches"] += 1
                    if worst is None or diff > worst["diff"]:
                        worst = {"scenario": k, "bucket": name, "date": c, "engine": eng, "simulator": sim[c], "diff": diff}
                s["max_abs_diff"] = max(s["max_abs_diff"], diff)
    rows = [s for s in stats.values() if s["buckets"]]
    total = {"method": "all", **{k: sum(r[k] for r in rows) for k in ("buckets", "checkpoints", "mismatches", "lines")},
             "max_abs_diff": max((r["max_abs_diff"] for r in rows), default=ZERO)}
    return {"scenarios": scenarios, "seed": seed, "rows": rows + [total], "cap_breaks": cap_breaks, "worst": worst,
            "seconds": round(time.perf_counter() - t0, 1)}


MUTANTS = {
    "tenure counted one day late": "tenure",
    "biweekly periods treated as weekly": "freq",
    "rounding mode ignored (always half_even)": "rounding",
    "carryover limit not applied": "carryover",
}


@contextmanager
def _mutant(kind: str):
    """Temporarily break the engine in one known way. Used to show the differential check can see bugs."""
    import pto_ledger.engine as eng

    saved = {k: getattr(eng, k) for k in ("tenure_months", "period_containing", "round_to")}
    saved_roll = eng._Bucket.rollover
    try:
        if kind == "tenure":
            eng.tenure_months = lambda h, d: saved["tenure_months"](h, d - DAY) if d > h else saved["tenure_months"](h, d)
        elif kind == "freq":
            eng.period_containing = lambda f, d, p: saved["period_containing"]("weekly" if f == "biweekly" else f, d, p)
        elif kind == "rounding":
            eng.round_to = lambda v, i, m: saved["round_to"](v, i, "half_even")
        elif kind == "carryover":
            def rollover(self, d):
                self.accrued_year = ZERO
            eng._Bucket.rollover = rollover
        yield
    finally:
        for k, v in saved.items():
            setattr(eng, k, v)
        eng._Bucket.rollover = saved_roll


def mutation_check(scenarios: int = 400, seed: int = 2026) -> list[dict]:
    out = []
    for label, kind in MUTANTS.items():
        with _mutant(kind):
            r = run_eval(scenarios, seed)
        tot = r["rows"][-1]
        out.append({"mutant": label, "mismatches": tot["mismatches"], "checkpoints": tot["checkpoints"],
                    "max_abs_diff": tot["max_abs_diff"], "detected": tot["mismatches"] > 0})
    return out


def format_mutants(rows: list[dict]) -> str:
    lines = ["| injected engine bug | checkpoints that disagree | max abs diff (h) | detected |", "|---|---:|---:|---|"]
    for r in rows:
        lines.append(f"| {r['mutant']} | {r['mismatches']} of {r['checkpoints']} | {format(r['max_abs_diff'], 'f')} | {'yes' if r['detected'] else 'NO'} |")
    return "\n".join(lines)


def format_table(result: dict) -> str:
    lines = ["| method | buckets | ledger lines | checkpoints | mismatches | max abs diff (h) |", "|---|---:|---:|---:|---:|---:|"]
    for r in result["rows"]:
        lines.append(f"| {r['method']} | {r['buckets']} | {r['lines']} | {r['checkpoints']} | {r['mismatches']} | {format(r['max_abs_diff'], 'f')} |")
    lines.append("")
    lines.append(f"{result['scenarios']} random employees, seed {result['seed']}, {result['seconds']}s. "
                 f"Accrual lines that pushed a balance over its cap: {result['cap_breaks']}.")
    if result["worst"]:
        w = result["worst"]
        lines.append(f"Worst mismatch: scenario {w['scenario']} bucket {w['bucket']} on {w['date']}: engine {w['engine']} vs simulator {w['simulator']}.")
    return "\n".join(lines)
