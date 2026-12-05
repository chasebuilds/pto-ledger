"""Self-contained frosted-glass HTML report. No external URLs, fonts or scripts."""

from __future__ import annotations

import json
from datetime import date
from importlib import resources

from pto_ledger import __version__
from pto_ledger.dataio import to_jsonable


def _payload(ds, results, as_of: date, bal, caps, forfeits, flags, liab) -> dict:
    ledger: dict[str, dict[str, list]] = {}
    for eid, res in results.items():
        per = ledger.setdefault(eid, {})
        for ln in res.lines:
            per.setdefault(ln.bucket, []).append([ln.date, ln.kind, ln.hours, ln.balance, ln.rule, ln.explanation, ln.flags, ln.lost])
    groups = []
    for g in ds.policy.groups.values():
        groups.append({"name": g.name, "description": g.description, "full_time_hours": g.full_time_hours, "buckets": [
            {"name": b.name, "method": b.method, "year_basis": b.year_basis, "waiting_period_days": b.waiting_period_days,
             "use_after_days": b.use_after_days, "cap": b.cap, "carryover_max": b.carryover_max, "annual_accrual_max": b.annual_accrual_max,
             "negative_floor": b.negative_floor, "payout_on_termination": b.payout_on_termination,
             "rounding": f"{b.rounding_increment} {b.rounding_mode}", "per_hours": b.per_hours, "description": b.description,
             "tiers": [{"name": t.name, "min_months": t.min_months, "hours": t.hours, "annual_hours": t.annual_hours,
                        "from": t.effective_from, "to": t.effective_to} for t in b.tiers]}
            for b in g.buckets.values()]})
    carry = {(g.name, b.name): b.carryover_max for g in ds.policy.groups.values() for b in g.buckets.values()}
    for r in bal:
        r["carryover_max"] = carry.get((r["policy_group"], r["bucket"]))
    emps = [{"id": e.employee_id, "name": e.name, "group": e.policy_group, "status": e.status, "hire": e.hire_date,
             "term": e.termination_date, "freq": e.pay_frequency, "rate": e.pay_rate} for e in ds.roster if e.employee_id in results]
    return to_jsonable({"as_of": as_of, "version": __version__, "employees": emps, "balances": bal, "caps": caps, "forfeits": forfeits,
                        "flags": flags, "liability": liab, "lint": [f.to_dict() for f in ds.findings], "groups": groups, "ledger": ledger})


def render(ds, results, as_of: date, bal, caps, forfeits, flags, liab) -> str:
    template = resources.files("pto_ledger").joinpath("templates", "report.html").read_text(encoding="utf-8")
    blob = json.dumps(_payload(ds, results, as_of, bal, caps, forfeits, flags, liab), separators=(",", ":"))
    blob = blob.replace("<", "\\u003c")  # still valid JSON, and no </script> or <!-- can appear
    return template.replace("__DATA__", blob)
