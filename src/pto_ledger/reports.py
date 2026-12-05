"""Load a dataset, run every employee, and build the report tables."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from pathlib import Path

from pto_ledger.dataio import InputError, read_adjustments, read_hours, read_leave, read_roster
from pto_ledger.dates import next_year_start, year_start_on_or_before
from pto_ledger.engine import Result, build_ledger
from pto_ledger.models import ZERO, Adjustment, Employee, HoursRow, LeaveRow, PolicySet, fmt_hours, money
from pto_ledger.policy import Finding, PolicyError, lint, load_policy_file

DEFAULT_NAMES = {"roster": ("roster.csv", "roster.xlsx"), "hours": ("hours.csv", "hours.xlsx"), "leave": ("leave.csv", "leave.xlsx"),
                 "adjustments": ("adjustments.csv", "adjustments.xlsx"), "policy": ("policies.toml",)}
NEAR_CAP = Decimal("0.9")


@dataclass
class Dataset:
    policy: PolicySet
    roster: list[Employee]
    hours: list[HoursRow] = field(default_factory=list)
    leaves: list[LeaveRow] = field(default_factory=list)
    adjustments: list[Adjustment] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)

    def employee(self, eid: str) -> Employee:
        for e in self.roster:
            if e.employee_id == eid:
                return e
        raise InputError(f"employee {eid!r} is not in the roster")

    def ledger(self, emp: Employee, through: date, extra: list[LeaveRow] = (), assume_scheduled_after: date | None = None,
               include_pending: bool = False) -> Result:
        group = self.policy.groups[emp.policy_group]
        eid = emp.employee_id
        return build_ledger(emp, group, self.policy.payroll, through,
                            [h for h in self.hours if h.employee_id == eid],
                            [r for r in self.leaves if r.employee_id == eid] + list(extra),
                            [a for a in self.adjustments if a.employee_id == eid],
                            assume_scheduled_after, include_pending)


def _pick(data_dir: Path | None, explicit, kind: str) -> Path | None:
    if explicit:
        return Path(explicit)
    if data_dir is None:
        return None
    for name in DEFAULT_NAMES[kind]:
        if (data_dir / name).exists():
            return data_dir / name
    return None


def load_dataset(data_dir=None, roster=None, hours=None, leave=None, adjustments=None, policy=None) -> Dataset:
    base = Path(data_dir) if data_dir else None
    rp, pp = _pick(base, roster, "roster"), _pick(base, policy, "policy")
    if rp is None or not rp.exists():
        raise InputError("no roster file (give --roster or a --data folder holding roster.csv)")
    if pp is None or not pp.exists():
        raise InputError("no policy file (give --policy or a --data folder holding policies.toml)")
    pol, findings = load_policy_file(pp)
    if any(f.severity == "error" for f in findings):
        raise PolicyError(findings)
    emps = read_roster(rp)
    findings += lint(pol, emps)
    if any(f.severity == "error" for f in findings):
        raise PolicyError(findings)
    return Dataset(pol, emps, read_hours(_pick(base, hours, "hours")), read_leave(_pick(base, leave, "leave")),
                   read_adjustments(_pick(base, adjustments, "adjustments")), findings)


def is_active(e: Employee, d: date) -> bool:
    return e.hire_date <= d and (e.termination_date is None or e.termination_date > d)


def run_all(ds: Dataset, as_of: date) -> dict[str, Result]:
    return {e.employee_id: ds.ledger(e, as_of) for e in ds.roster if e.hire_date <= as_of}


def balance_rows(ds: Dataset, results: dict[str, Result], as_of: date) -> list[dict]:
    rows = []
    for eid, res in results.items():
        e = res.employee
        group = ds.policy.groups[e.policy_group]
        for name, b in group.buckets.items():
            bal = res.balance(name, as_of)
            active = is_active(e, as_of)
            liab = money(bal * e.pay_rate) if (active and b.payout_on_termination and bal > 0) else ZERO
            ys = year_start_on_or_before(b.year_basis, e.hire_date, as_of)
            lost = sum((ln.lost for ln in res.lines if ln.bucket == name and ys <= ln.date <= as_of), ZERO)
            rows.append({
                "employee_id": eid, "name": e.name, "policy_group": e.policy_group, "status": e.status,
                "active": active, "bucket": name, "method": b.method, "balance": bal, "cap": b.cap,
                "pct_of_cap": (bal / b.cap * 100).quantize(Decimal("0.1")) if b.cap else None,
                "lost_to_limits_this_year": lost, "pay_rate": e.pay_rate, "payout_on_termination": b.payout_on_termination,
                "liability": liab,
            })
    return rows


def cap_warnings(ds: Dataset, rows: list[dict]) -> list[dict]:
    out = []
    for r in rows:
        if not r["active"] or r["cap"] is None or r["cap"] == 0:
            continue
        if r["balance"] >= r["cap"]:
            level, msg = "at_cap", "accrual stopped until leave is used"
        elif r["balance"] >= r["cap"] * NEAR_CAP:
            level, msg = "near_cap", f"within {fmt_hours(r['cap'] - r['balance'])}h of the cap"
        else:
            continue
        out.append({"employee_id": r["employee_id"], "name": r["name"], "bucket": r["bucket"], "level": level, "balance": r["balance"],
                    "cap": r["cap"], "lost_to_limits_this_year": r["lost_to_limits_this_year"], "message": msg})
    return out


def forfeiture_rows(ds: Dataset, as_of: date) -> list[dict]:
    """Project each active employee to their next policy-year start and report what the carryover limit would take.
    Assumes scheduled hours for per-hour accrual after `as_of` and includes approved future leave, not pending."""
    out = []
    for e in ds.roster:
        if not is_active(e, as_of):
            continue
        group = ds.policy.groups[e.policy_group]
        limited = {n: b for n, b in group.buckets.items() if b.carryover_max is not None}
        if not limited:
            continue
        ends = {n: next_year_start(b.year_basis, e.hire_date, as_of) for n, b in limited.items()}
        res = ds.ledger(e, max(ends.values()), assume_scheduled_after=as_of)
        for n, b in limited.items():
            for ln in res.lines:
                if ln.bucket == n and ln.kind == "carryover_forfeit" and ln.date == ends[n]:
                    out.append({"employee_id": e.employee_id, "name": e.name, "bucket": n, "forfeit_on": ln.date,
                                "projected_balance": ln.balance - ln.hours, "carryover_max": b.carryover_max,
                                "forfeit_hours": -ln.hours, "days_left": (ln.date - as_of).days,
                                "value": money(-ln.hours * e.pay_rate)})
    out.sort(key=lambda r: (r["forfeit_on"], r["employee_id"]))
    return out


def flag_rows(results: dict[str, Result]) -> list[dict]:
    out = []
    for res in results.values():
        for ln in res.lines:
            for f in ln.flags:
                if f != "capped":
                    out.append({"employee_id": ln.employee_id, "bucket": ln.bucket, "date": ln.date, "flag": f, "hours": ln.hours,
                                "balance": ln.balance, "explanation": ln.explanation})
        for w in res.warnings:
            out.append({"employee_id": res.employee.employee_id, "bucket": "", "date": None, "flag": "input_warning", "hours": None,
                        "balance": None, "explanation": w})
    return out


def liability_summary(rows: list[dict]) -> list[dict]:
    by: dict[str, dict] = {}
    for r in rows:
        if r["liability"] > 0:
            s = by.setdefault(r["bucket"], {"bucket": r["bucket"], "employees": 0, "hours": ZERO, "liability": ZERO})
            s["employees"] += 1
            s["hours"] += r["balance"]
            s["liability"] += r["liability"]
    out = sorted(by.values(), key=lambda s: s["bucket"])
    if out:
        out.append({"bucket": "TOTAL", "employees": len({r["employee_id"] for r in rows if r["liability"] > 0}),
                    "hours": sum((s["hours"] for s in out), ZERO), "liability": sum((s["liability"] for s in out), ZERO)})
    return out


def ledger_rows(results: dict[str, Result]) -> list[dict]:
    return [{"date": ln.date, "employee_id": ln.employee_id, "bucket": ln.bucket, "kind": ln.kind, "hours": ln.hours,
             "balance": ln.balance, "lost": ln.lost, "flags": ln.flags, "rule": ln.rule, "explanation": ln.explanation}
            for res in results.values() for ln in res.lines]


def project(ds: Dataset, eid: str, target: date, as_of: date, requests: list[LeaveRow] = (), include_pending: bool = True) -> dict:
    """Balance at `target` with approved leave only, then with pending leave and what-if requests added."""
    e = ds.employee(eid)
    if target < as_of:
        raise InputError(f"projection date {target} is before as-of {as_of}")
    group = ds.policy.groups[e.policy_group]
    for r in requests:
        if r.bucket not in group.buckets:
            raise InputError(f"bucket {r.bucket!r} is not in policy group {e.policy_group!r} (has {', '.join(group.buckets)})")
    base = ds.ledger(e, target, assume_scheduled_after=as_of)
    scen = ds.ledger(e, target, extra=list(requests), assume_scheduled_after=as_of, include_pending=include_pending)
    buckets = []
    for n, b in group.buckets.items():
        after = [ln for ln in scen.lines if ln.bucket == n and ln.date > as_of]
        low = min(after, key=lambda ln: ln.balance, default=None)
        breaches = [ln for ln in after if "exceeds_negative_allowance" in ln.flags]
        buckets.append({
            "bucket": n, "balance_as_of": base.balance(n, as_of), "projected_approved_only": base.balance(n, target),
            "projected_with_requests": scen.balance(n, target), "negative_floor": b.negative_floor,
            "lowest_balance": low.balance if low else scen.balance(n, as_of), "lowest_on": low.date if low else None,
            "breaches_floor": bool(breaches), "breach_dates": [ln.date for ln in breaches],
            "forfeits": [{"date": ln.date, "hours": -ln.hours} for ln in after if ln.kind == "carryover_forfeit"],
            "lines": [ln for ln in after],
        })
    return {"employee_id": eid, "name": e.name, "as_of": as_of, "target": target, "include_pending": include_pending,
            "requests": [{"bucket": r.bucket, "date": r.date, "hours": r.hours} for r in requests], "buckets": buckets,
            "verdict": "fits" if not any(b["breaches_floor"] for b in buckets) else "breaks the negative-balance floor"}


def latest_hours_date(ds: Dataset) -> date | None:
    return max((h.period_end for h in ds.hours), default=None)
