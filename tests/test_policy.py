from __future__ import annotations

import tomllib
from datetime import date
from decimal import Decimal

from pto_ledger.generate import sample_policy_text
from pto_ledger.models import Employee
from pto_ledger.policy import lint, parse_policy

BASE = """
[groups.g.buckets.vac]
method = "{method}"
{extra}
tiers = [{tiers}]
"""


def findings(method="per_period", extra="", tiers="{ min_years = 0, hours = 4 }", roster=None):
    pol, out = parse_policy(tomllib.loads(BASE.format(method=method, extra=extra, tiers=tiers)))
    if not any(f.severity == "error" for f in out):
        out += lint(pol, roster)
    return {f.rule for f in out}, out


def test_sample_policy_is_clean_of_errors():
    pol, out = parse_policy(tomllib.loads(sample_policy_text()))
    out += lint(pol)
    assert not [f for f in out if f.severity == "error"]
    assert set(pol.groups) == {"office", "field"}
    assert pol.groups["office"].buckets["vacation"].tiers[0].annual_hours == Decimal(80)


def test_toml_floats_become_exact_decimals():
    pol, _ = parse_policy(tomllib.loads(BASE.format(method="per_period", extra="", tiers="{ min_years = 0, hours = 3.08 }")))
    assert pol.groups["g"].buckets["vac"].tiers[0].hours == Decimal("3.08")


def test_unknown_key_is_an_error():
    rules, _ = findings(extra="carry_over = 5")
    assert "PL001" in rules


def test_bad_values_are_errors():
    assert "PL002" in findings(method="weekly")[0]
    assert "PL002" in findings(extra="negative_floor = 8")[0]
    assert "PL002" in findings(extra='rounding_increment = "0"')[0]
    assert "PL002" in findings(method="per_hour")[0]  # no per_hours
    assert "PL002" in findings(tiers="{ min_years = 0 }")[0]  # neither hours nor annual_hours
    assert "PL002" in findings(method="front_load", tiers="{ min_years = 0, annual_hours = 40 }")[0]


def test_cap_below_annual_accrual_with_no_carryover():
    # 4 h x 26 periods = 104 > cap 40, and carryover_max = 0
    rules, out = findings(extra="cap = 40\ncarryover_max = 0")
    assert "PL006" in rules
    assert "104" in next(f.message for f in out if f.rule == "PL006")


def test_cap_below_annual_with_carryover_is_only_info():
    rules, _ = findings(extra="cap = 40\ncarryover_max = 20")
    assert "PL010" in rules and "PL006" not in rules


def test_carryover_not_below_cap():
    assert "PL007" in findings(extra="cap = 40\ncarryover_max = 40")[0]


def test_front_load_grant_above_cap():
    assert "PL005" in findings(method="front_load", extra="cap = 24", tiers="{ min_years = 0, hours = 40 }")[0]


def test_overlapping_tiers_are_ambiguous():
    tiers = "{ min_years = 0, hours = 4 }, { min_years = 0, hours = 5, effective_from = 2026-01-01 }"
    assert "PL004" in findings(tiers=tiers)[0]
    tiers = "{ min_years = 0, hours = 4, effective_to = 2025-12-31 }, { min_years = 0, hours = 5, effective_from = 2026-01-01 }"
    assert "PL004" not in findings(tiers=tiers)[0]


def test_no_tier_at_hire_warns():
    assert "PL003" in findings(tiers="{ min_years = 1, hours = 4 }")[0]


def test_unbounded_balance_is_noted():
    assert "PL009" in findings()[0]


def test_effective_to_before_from():
    assert "PL014" in findings(tiers="{ min_years = 0, hours = 4, effective_from = 2026-01-01, effective_to = 2025-01-01 }")[0]


def test_roster_group_must_exist():
    e = Employee("E1", date(2025, 1, 1), "biweekly", "missing")
    assert "PL015" in findings(roster=[e])[0]


def test_syntax_error_reported(tmp_path):
    from pto_ledger.policy import load_policy_file

    p = tmp_path / "bad.toml"
    p.write_text("[groups\n", encoding="utf-8")
    _, out = load_policy_file(p)
    assert out[0].rule == "PL000"
