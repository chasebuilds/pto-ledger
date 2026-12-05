"""Load policies from TOML and lint them for contradictory settings.

Loading collects every problem it can find instead of stopping at the first one, so
`lint-policy` can show all of them. Structural errors make a policy unusable; `run` refuses it.
"""

from __future__ import annotations

import tomllib
from dataclasses import asdict, dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pto_ledger.models import (
    METHODS,
    ROUNDING_MODES,
    YEAR_BASES,
    ZERO,
    BucketPolicy,
    Employee,
    Payroll,
    PolicyGroup,
    PolicySet,
    Tier,
    fmt_hours,
)

BUCKET_KEYS = {
    "method", "year_basis", "waiting_period_days", "use_after_days", "cap", "carryover_max", "annual_accrual_max",
    "negative_floor", "payout_on_termination", "rounding_increment", "rounding_mode", "prorate_part_time",
    "prorate_first_year", "per_hours", "tiers", "description",
}
TIER_KEYS = {"min_years", "min_months", "hours", "annual_hours", "effective_from", "effective_to", "label"}
GROUP_KEYS = {"full_time_hours", "description", "buckets"}
PAYROLL_KEYS = {"weekly_anchor", "biweekly_anchor"}
TOP_KEYS = {"payroll", "groups"}

# Assumptions used only to estimate a year of accrual for linting.
LINT_PERIODS_PER_YEAR = 26
LINT_HOURS_PER_YEAR = Decimal(2080)


@dataclass
class Finding:
    rule: str
    severity: str  # error | warning | info
    where: str
    message: str

    def to_dict(self) -> dict:
        return asdict(self)


class PolicyError(ValueError):
    def __init__(self, findings: list[Finding]):
        self.findings = findings
        super().__init__("; ".join(f"{f.where}: {f.message}" for f in findings if f.severity == "error"))


def _dec(v, where: str, key: str, out: list[Finding]) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float, str)):
        out.append(Finding("PL002", "error", where, f"{key} must be a number, got {v!r}"))
        return None
    try:
        d = Decimal(str(v))
    except InvalidOperation:
        out.append(Finding("PL002", "error", where, f"{key} must be a number, got {v!r}"))
        return None
    if not d.is_finite():
        out.append(Finding("PL002", "error", where, f"{key} must be finite"))
        return None
    return d


def _date(v, where: str, key: str, out: list[Finding]) -> date | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    if isinstance(v, str):
        try:
            return date.fromisoformat(v)
        except ValueError:
            pass
    out.append(Finding("PL002", "error", where, f"{key} must be a date like 2026-01-01, got {v!r}"))
    return None


def _int(v, where: str, key: str, out: list[Finding], default: int = 0) -> int:
    if v is None:
        return default
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        out.append(Finding("PL002", "error", where, f"{key} must be a whole number >= 0, got {v!r}"))
        return default
    return v


def _unknown(d: dict, allowed: set[str], where: str, out: list[Finding]) -> None:
    for k in sorted(set(d) - allowed):
        out.append(Finding("PL001", "error", where, f"unknown key {k!r} (allowed: {', '.join(sorted(allowed))})"))


def _tier(raw, where: str, out: list[Finding]) -> Tier | None:
    if not isinstance(raw, dict):
        out.append(Finding("PL002", "error", where, "each tier must be a table"))
        return None
    _unknown(raw, TIER_KEYS, where, out)
    if "min_years" in raw and "min_months" in raw:
        out.append(Finding("PL002", "error", where, "give min_years or min_months, not both"))
    months = _int(raw.get("min_months"), where, "min_months", out) if "min_months" in raw else 12 * _int(raw.get("min_years"), where, "min_years", out)
    hours = _dec(raw.get("hours"), where, "hours", out)
    annual = _dec(raw.get("annual_hours"), where, "annual_hours", out)
    if (hours is None) == (annual is None):
        out.append(Finding("PL002", "error", where, "a tier needs exactly one of hours or annual_hours"))
    for k, v in (("hours", hours), ("annual_hours", annual)):
        if v is not None and v < 0:
            out.append(Finding("PL002", "error", where, f"{k} cannot be negative"))
    t = Tier(months, hours, annual, _date(raw.get("effective_from"), where, "effective_from", out),
             _date(raw.get("effective_to"), where, "effective_to", out), str(raw.get("label", "")))
    if t.effective_from and t.effective_to and t.effective_to < t.effective_from:
        out.append(Finding("PL014", "error", where, f"effective_to {t.effective_to} is before effective_from {t.effective_from}"))
    return t


def _bucket(name: str, raw, where: str, out: list[Finding]) -> BucketPolicy | None:
    if not isinstance(raw, dict):
        out.append(Finding("PL002", "error", where, "bucket must be a table"))
        return None
    _unknown(raw, BUCKET_KEYS, where, out)
    method = raw.get("method")
    if method not in METHODS:
        out.append(Finding("PL002", "error", where, f"method must be one of {', '.join(METHODS)}, got {method!r}"))
        method = "per_period"
    basis = raw.get("year_basis", "calendar")
    if basis not in YEAR_BASES:
        out.append(Finding("PL002", "error", where, f"year_basis must be calendar or anniversary, got {basis!r}"))
        basis = "calendar"
    mode = raw.get("rounding_mode", "half_up")
    if mode not in ROUNDING_MODES:
        out.append(Finding("PL002", "error", where, f"rounding_mode must be one of {', '.join(ROUNDING_MODES)}, got {mode!r}"))
        mode = "half_up"
    inc = _dec(raw.get("rounding_increment", "0.01"), where, "rounding_increment", out)
    if inc is None or inc <= 0:
        out.append(Finding("PL002", "error", where, "rounding_increment must be > 0"))
        inc = Decimal("0.01")
    floor = _dec(raw.get("negative_floor", 0), where, "negative_floor", out)
    floor = ZERO if floor is None else floor
    if floor > 0:
        out.append(Finding("PL002", "error", where, "negative_floor is the lowest allowed balance, so it must be 0 or negative (e.g. -16)"))
    per_hours = _dec(raw.get("per_hours"), where, "per_hours", out)
    if method == "per_hour" and (per_hours is None or per_hours <= 0):
        out.append(Finding("PL002", "error", where, "per_hour needs per_hours > 0 (e.g. per_hours = 30 with hours = 1 for 1 hour per 30 worked)"))
    if method != "per_hour" and per_hours is not None:
        out.append(Finding("PL002", "error", where, "per_hours only applies to method = per_hour"))
    raw_tiers = raw.get("tiers")
    if not isinstance(raw_tiers, list) or not raw_tiers:
        out.append(Finding("PL002", "error", where, "tiers must be a non-empty array of tables"))
        raw_tiers = []
    tiers = tuple(t for i, r in enumerate(raw_tiers) if (t := _tier(r, f"{where}.tiers[{i}]", out)) is not None)
    if method in ("per_hour", "front_load") and any(t.annual_hours is not None for t in tiers):
        out.append(Finding("PL002", "error", where, f"annual_hours is for per_period or monthly; {method} tiers use hours"))
    for key in ("cap", "carryover_max", "annual_accrual_max"):
        v = _dec(raw.get(key), where, key, out)
        if v is not None and v < 0:
            out.append(Finding("PL002", "error", where, f"{key} cannot be negative"))
    for key in ("payout_on_termination", "prorate_part_time", "prorate_first_year"):
        if key in raw and not isinstance(raw[key], bool):
            out.append(Finding("PL002", "error", where, f"{key} must be true or false"))
    return BucketPolicy(
        name=name, method=method, tiers=tiers, year_basis=basis,
        waiting_period_days=_int(raw.get("waiting_period_days"), where, "waiting_period_days", out),
        use_after_days=_int(raw.get("use_after_days"), where, "use_after_days", out),
        cap=_dec(raw.get("cap"), where, "cap", []), carryover_max=_dec(raw.get("carryover_max"), where, "carryover_max", []),
        annual_accrual_max=_dec(raw.get("annual_accrual_max"), where, "annual_accrual_max", []),
        negative_floor=min(floor, ZERO), payout_on_termination=bool(raw.get("payout_on_termination", False)),
        rounding_increment=inc, rounding_mode=mode, prorate_part_time=bool(raw.get("prorate_part_time", True)),
        prorate_first_year=bool(raw.get("prorate_first_year", True)), per_hours=per_hours, description=str(raw.get("description", "")),
    )


def parse_policy(data: dict) -> tuple[PolicySet, list[Finding]]:
    out: list[Finding] = []
    _unknown(data, TOP_KEYS, "policy", out)
    pr = data.get("payroll", {}) or {}
    _unknown(pr, PAYROLL_KEYS, "payroll", out)
    payroll = Payroll(_date(pr.get("weekly_anchor"), "payroll", "weekly_anchor", out) or Payroll.weekly_anchor,
                      _date(pr.get("biweekly_anchor"), "payroll", "biweekly_anchor", out) or Payroll.biweekly_anchor)
    groups: dict[str, PolicyGroup] = {}
    raw_groups = data.get("groups")
    if not isinstance(raw_groups, dict) or not raw_groups:
        out.append(Finding("PL002", "error", "groups", "define at least one [groups.<name>] table"))
        raw_groups = {}
    for gname, graw in raw_groups.items():
        where = f"groups.{gname}"
        if not isinstance(graw, dict):
            out.append(Finding("PL002", "error", where, "group must be a table"))
            continue
        _unknown(graw, GROUP_KEYS, where, out)
        fth = _dec(graw.get("full_time_hours", 40), where, "full_time_hours", out) or Decimal(40)
        if fth <= 0:
            out.append(Finding("PL002", "error", where, "full_time_hours must be > 0"))
            fth = Decimal(40)
        buckets = {}
        for bname, braw in (graw.get("buckets") or {}).items():
            b = _bucket(bname, braw, f"{where}.buckets.{bname}", out)
            if b:
                buckets[bname] = b
        if not buckets:
            out.append(Finding("PL002", "error", where, "group has no buckets"))
        groups[gname] = PolicyGroup(gname, buckets, fth, str(graw.get("description", "")))
    return PolicySet(payroll, groups), out


def load_policy_file(path: str | Path) -> tuple[PolicySet, list[Finding]]:
    p = Path(path)
    try:
        data = tomllib.loads(p.read_text(encoding="utf-8-sig"))
    except tomllib.TOMLDecodeError as e:
        return PolicySet(Payroll(), {}), [Finding("PL000", "error", str(p.name), f"TOML syntax: {e}")]
    return parse_policy(data)


def load_policy(path: str | Path) -> PolicySet:
    policy, findings = load_policy_file(path)
    if any(f.severity == "error" for f in findings):
        raise PolicyError(findings)
    return policy


def annual_estimate(b: BucketPolicy, t: Tier) -> Decimal:
    """Rough full-time accrual per year for one tier, used only by the linter."""
    if t.annual_hours is not None:
        return t.annual_hours
    h = t.hours or ZERO
    if b.method == "per_period":
        return h * LINT_PERIODS_PER_YEAR
    if b.method == "monthly":
        return h * 12
    if b.method == "per_hour":
        return LINT_HOURS_PER_YEAR * h / (b.per_hours or 1)
    return h


def lint(policy: PolicySet, roster: list[Employee] | None = None) -> list[Finding]:
    """Semantic checks on a policy that parsed. Structural errors come from parse_policy."""
    out: list[Finding] = []
    for g in policy.groups.values():
        for b in g.buckets.values():
            where = f"groups.{g.name}.buckets.{b.name}"
            if not b.tiers:
                continue
            if not any(t.min_months == 0 and t.effective_to is None for t in b.tiers):
                out.append(Finding("PL003", "warning", where, "no open-ended tier starts at 0 months of service, so some employees accrue nothing in some windows"))
            seen: dict[int, list[Tier]] = {}
            for t in b.tiers:
                for other in seen.get(t.min_months, []):
                    lo = max(t.effective_from or date.min, other.effective_from or date.min)
                    hi = min(t.effective_to or date.max, other.effective_to or date.max)
                    if lo <= hi:
                        out.append(Finding("PL004", "error", where, f"two tiers start at {t.min_months} months with overlapping effective dates ({lo} to {hi}); the engine would have to guess"))
                seen.setdefault(t.min_months, []).append(t)
            top = max(annual_estimate(b, t) for t in b.tiers)
            basis = {"per_period": f"{LINT_PERIODS_PER_YEAR} periods", "per_hour": f"{LINT_HOURS_PER_YEAR} hours worked"}.get(b.method, "one year")
            if b.method == "front_load" and b.cap is not None and any((t.hours or ZERO) > b.cap for t in b.tiers):
                out.append(Finding("PL005", "error", where, f"a front-load grant is larger than the cap {fmt_hours(b.cap)}h, so every grant is cut short"))
            if b.cap is not None and b.carryover_max == 0 and top > b.cap:
                out.append(Finding("PL006", "warning", where,
                                   f"cap {fmt_hours(b.cap)}h is below the top annual accrual of about {fmt_hours(top)}h ({basis}) and nothing carries over: "
                                   "an employee who saves leave stops accruing at the cap and loses the rest at year end"))
            elif b.cap is not None and b.method != "front_load" and top > b.cap:
                out.append(Finding("PL010", "info", where, f"cap {fmt_hours(b.cap)}h is below the top annual accrual of about {fmt_hours(top)}h ({basis}); savers will hit it"))
            if b.cap is not None and b.carryover_max is not None and b.carryover_max >= b.cap:
                out.append(Finding("PL007", "warning", where, f"carryover_max {fmt_hours(b.carryover_max)}h is not below cap {fmt_hours(b.cap)}h, so the carryover limit never binds"))
            if b.annual_accrual_max is not None and b.annual_accrual_max < top:
                out.append(Finding("PL008", "info", where, f"annual_accrual_max {fmt_hours(b.annual_accrual_max)}h is below the top annual accrual of about {fmt_hours(top)}h, so it binds every year"))
            if b.cap is None and b.carryover_max is None and b.annual_accrual_max is None:
                out.append(Finding("PL009", "info", where, "no cap, no carryover limit and no annual limit: balances and payout liability can grow without bound"))
            if b.waiting_period_days > 365:
                out.append(Finding("PL011", "warning", where, f"waiting period of {b.waiting_period_days} days is longer than a year"))
            if b.method == "per_hour" and b.prorate_part_time is False:
                out.append(Finding("PL012", "info", where, "prorate_part_time has no effect on per_hour accrual, which already follows hours worked"))
            if b.use_after_days and b.negative_floor == 0 and b.use_after_days < b.waiting_period_days:
                out.append(Finding("PL013", "info", where, "use_after_days ends before accrual starts and no negative balance is allowed, so early use always breaks the floor"))
    if roster is not None:
        for e in roster:
            if e.policy_group not in policy.groups:
                out.append(Finding("PL015", "error", f"roster:{e.employee_id}", f"policy group {e.policy_group!r} is not defined in the policy file"))
    return out
