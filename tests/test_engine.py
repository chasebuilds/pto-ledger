"""Hand-checked scenarios. The arithmetic for every expected number is in the comment above it."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from conftest import PAYROLL, D, bucket, emp, kinds, run

from pto_ledger.dates import add_months, pay_dates_in_year, period_containing, tenure_months, year_start_on_or_before
from pto_ledger.models import HoursRow, LeaveRow, Payroll, Tier, round_to

# --- rounding --------------------------------------------------------------------------------------

@pytest.mark.parametrize("value,inc,mode,expected", [
    ("2.345", "0.01", "half_up", "2.35"),
    ("2.345", "0.01", "half_even", "2.34"),   # 234.5 -> 234 (even)
    ("2.355", "0.01", "half_even", "2.36"),   # 235.5 -> 236 (even)
    ("2.349", "0.01", "down", "2.34"),
    ("2.341", "0.01", "up", "2.35"),
    ("7.364", "0.25", "down", "7.25"),        # 7.364 / 0.25 = 29.456 -> 29 x 0.25
    ("7.38", "0.25", "half_up", "7.50"),      # 29.52 -> 30 x 0.25
    ("2.00", "0.01", "up", "2.00"),           # exact values never move
])
def test_round_to(value, inc, mode, expected):
    assert round_to(D(value), D(inc), mode) == D(expected)


def test_round_to_works_on_exact_fractions():
    from fractions import Fraction

    # 160/12 x 0.75 is exactly 10; a decimal approximation 9.99999... would round down to 9.99
    assert round_to(Fraction(160, 12) * Fraction(3, 4), D("0.01"), "down") == D("10.00")


# --- calendar helpers ------------------------------------------------------------------------------

def test_add_months_and_tenure_clamp_to_month_end():
    assert add_months(date(2025, 1, 31), 1) == date(2025, 2, 28)
    assert add_months(date(2024, 2, 29), 12) == date(2025, 2, 28)
    assert add_months(date(2024, 2, 29), 48) == date(2028, 2, 29)
    assert tenure_months(date(2024, 2, 29), date(2025, 2, 27)) == 11
    assert tenure_months(date(2024, 2, 29), date(2025, 2, 28)) == 12
    assert year_start_on_or_before("anniversary", date(2024, 2, 29), date(2025, 3, 1)) == date(2025, 2, 28)


def test_biweekly_26_and_27_pay_date_years():
    # anchor 2027-01-01: pay dates 2027-01-01 + 14k. 26 x 14 = 364, so 2027-12-31 is the 27th pay date in 2027.
    p = Payroll(biweekly_anchor=date(2027, 1, 1))
    assert pay_dates_in_year("biweekly", 2027, p) == 27
    # 2026: 2027-01-01 - 364 days = 2026-01-02 is the first pay date, 2026-12-18 the 26th.
    assert pay_dates_in_year("biweekly", 2026, p) == 26
    assert pay_dates_in_year("semimonthly", 2026, p) == 24
    assert pay_dates_in_year("weekly", 2026, Payroll(weekly_anchor=date(2026, 1, 2))) == 52


def test_period_containing():
    assert period_containing("biweekly", date(2025, 1, 10), PAYROLL) == (date(2025, 1, 4), date(2025, 1, 17))
    assert period_containing("semimonthly", date(2025, 2, 20), PAYROLL) == (date(2025, 2, 16), date(2025, 2, 28))


# --- each accrual method ---------------------------------------------------------------------------

def test_per_period_fixed_full_periods():
    # hire on a period start (Jan 4); pay dates Jan 17, Jan 31, Feb 14: 3 x 4.00 = 12.00
    res = run(bucket(), emp(date(2025, 1, 4)), date(2025, 2, 14))
    assert [ln.hours for ln in kinds(res, "accrual")] == [D("4.00")] * 3
    assert res.balance("vac") == D("12.00")


def test_per_period_partial_first_period_is_day_weighted():
    # hire Jan 11 in the Jan 4..Jan 17 period: eligible Jan 11..17 = 7 of 14 days -> 4 x 7/14 = 2.00
    res = run(bucket(), emp(date(2025, 1, 11)), date(2025, 1, 17))
    assert res.balance("vac") == D("2.00")
    assert "x 7d" in res.lines[0].explanation and "/ 14d" in res.lines[0].explanation


def test_period_in_progress_is_not_posted():
    # as-of Jan 30 is inside the Jan 18..31 period, so only the Jan 17 accrual exists
    res = run(bucket(), emp(date(2025, 1, 4)), date(2025, 1, 30))
    assert res.balance("vac") == D("4.00")


def test_per_hour_one_per_thirty():
    # 80 hours worked in a full period at 1 hour per 30 worked: 80 / 30 = 2.6666... -> 2.6667 at 0.0001
    b = bucket("per_hour", [Tier(0, hours=D(1))], per_hours=D(30), rounding_increment=D("0.0001"))
    res = run(b, emp(date(2025, 1, 4)), date(2025, 1, 31),
              hours=[HoursRow("E1", date(2025, 1, 17), D(80)), HoursRow("E1", date(2025, 1, 31), D(45))])
    # second period: 45 / 30 = 1.5
    assert [ln.hours for ln in kinds(res, "accrual")] == [D("2.6667"), D("1.5000")]


def test_per_hour_ignores_part_time_fte():
    # hours worked already reflect part time: 30 / 30 = 1.00 even with scheduled 20 of 40
    b = bucket("per_hour", [Tier(0, hours=D(1))], per_hours=D(30))
    res = run(b, emp(date(2025, 1, 4), status="part_time", sched=D(20)), date(2025, 1, 17), hours=[HoursRow("E1", date(2025, 1, 17), D(30))])
    assert res.balance("vac") == D("1.00")


def test_monthly_full_and_partial_month():
    # 6.67/month. Hire Mar 16: March eligible Mar 16..31 = 16 of 31 days: 6.67 x 16/31 = 3.4425... -> 3.44
    # April 6.67, May 6.67. Total 3.44 + 6.67 + 6.67 = 16.78
    b = bucket("monthly", [Tier(0, hours=D("6.67"))])
    res = run(b, emp(date(2025, 3, 16), freq="weekly"), date(2025, 5, 31))
    assert [ln.hours for ln in kinds(res, "accrual")] == [D("3.44"), D("6.67"), D("6.67")]
    assert res.balance("vac") == D("16.78")


def test_monthly_annual_hours_divides_by_twelve():
    # annual 120 -> 10.00 a month, three months = 30.00
    b = bucket("monthly", [Tier(0, annual_hours=D(120))])
    assert run(b, emp(date(2025, 1, 1)), date(2025, 3, 31)).balance("vac") == D("30.00")


def test_front_load_mid_year_hire_is_prorated():
    # calendar year, hire Apr 1 2025: Apr 1..Dec 31 = 30+31+30+31+31+30+31+30+31 = 275 days of 365
    # 80 x 275/365 = 60.2739... -> 60.27; then a full 80 on Jan 1 2026 (no carryover limit)
    b = bucket("front_load", [Tier(0, hours=D(80))])
    res = run(b, emp(date(2025, 4, 1)), date(2026, 1, 1))
    assert [ln.hours for ln in kinds(res, "grant")] == [D("60.27"), D("80.00")]
    assert "275/365" in res.lines[0].explanation


def test_front_load_without_first_year_proration():
    b = bucket("front_load", [Tier(0, hours=D(80))], prorate_first_year=False)
    assert run(b, emp(date(2025, 4, 1)), date(2025, 12, 31)).balance("vac") == D("80.00")


def test_front_load_anniversary_year_grants_on_hire_date():
    # anniversary basis: hire date is a year start, so the first grant is full (40), then 40 again a year later
    b = bucket("front_load", [Tier(0, hours=D(40))], year_basis="anniversary")
    res = run(b, emp(date(2025, 6, 10)), date(2026, 6, 10))
    assert [(ln.date, ln.hours) for ln in kinds(res, "grant")] == [(date(2025, 6, 10), D("40.00")), (date(2026, 6, 10), D("40.00"))]


def test_front_load_waiting_period_prorates_from_eligibility():
    # hire Jan 1 2025, 90-day wait -> eligible Apr 1 (Jan 31 + Feb 28 + Mar 31 = 90 days later)
    # Apr 1..Dec 31 = 275 of 365 -> 40 x 275/365 = 30.1369... -> 30.14
    b = bucket("front_load", [Tier(0, hours=D(40))], waiting_period_days=90)
    res = run(b, emp(date(2025, 1, 1)), date(2025, 12, 31))
    assert [(ln.date, ln.hours) for ln in res.lines] == [(date(2025, 4, 1), D("30.14"))]


# --- caps, tiers, carryover ------------------------------------------------------------------------

def test_cap_hit_mid_period_credits_only_the_room_left():
    # cap 10, 4 per period: 4, 8, then 12 would exceed -> credit 2 (lost 2), then 0 (lost 4)
    res = run(bucket(cap=D(10)), emp(date(2025, 1, 4)), date(2025, 2, 28))
    acc = kinds(res, "accrual")
    assert [ln.hours for ln in acc] == [D("4.00"), D("4.00"), D("2.00"), D("0.00")]
    assert [ln.lost for ln in acc] == [D(0), D(0), D("2.00"), D("4.00")]
    assert "capped" in acc[2].flags and "accrual stopped" in acc[3].explanation


def test_cap_resumes_after_usage():
    # at cap 8 after two periods; use 6 on Feb 3 -> 2; Feb 14 accrual 4 -> 6
    res = run(bucket(cap=D(8)), emp(date(2025, 1, 4)), date(2025, 2, 14), leaves=[LeaveRow("E1", "vac", date(2025, 2, 3), D(6))])
    assert res.balance("vac") == D("6.00")


def test_tier_change_mid_period_is_split_by_day():
    # hire 2024-01-10, tier 4/period, then 6/period from 12 months (2025-01-10).
    # Period 2025-01-04..01-17: Jan 4..9 = 6 days at 4, Jan 10..17 = 8 days at 6
    # (4 x 6 + 6 x 8) / 14 = 72 / 14 = 5.142857 -> 5.14
    b = bucket(tiers=[Tier(0, hours=D(4)), Tier(12, hours=D(6))])
    res = run(b, emp(date(2024, 1, 10)), date(2025, 1, 31))
    acc = kinds(res, "accrual")
    jan17 = next(ln for ln in acc if ln.date == date(2025, 1, 17))
    assert jan17.hours == D("5.14")
    assert "x 6d" in jan17.explanation and "x 8d" in jan17.explanation
    assert next(ln for ln in acc if ln.date == date(2025, 1, 31)).hours == D("6.00")


def test_tier_effective_date_policy_change():
    # a policy change: from 2025-01-11 everyone earns 6 instead of 4. Period Jan 4..17: 7 days at 4 + 7 at 6 = 70/14 = 5.00
    b = bucket(tiers=[Tier(0, hours=D(4), effective_to=date(2025, 1, 10)), Tier(0, hours=D(6), effective_from=date(2025, 1, 11))])
    res = run(b, emp(date(2024, 6, 1)), date(2025, 1, 17))
    assert kinds(res, "accrual")[-1].hours == D("5.00")


def test_carryover_forfeit_at_calendar_year_end():
    # front-load 40 on 2024-01-01, used 8 -> 32. Jan 1 2025: carryover 16 -> forfeit 16, then grant 40 -> 56
    b = bucket("front_load", [Tier(0, hours=D(40))], carryover_max=D(16))
    res = run(b, emp(date(2024, 1, 1)), date(2025, 1, 1), leaves=[LeaveRow("E1", "vac", date(2024, 5, 1), D(8))])
    f = kinds(res, "carryover_forfeit")
    assert [(ln.date, ln.hours, ln.balance) for ln in f] == [(date(2025, 1, 1), D(-16), D(16))]
    assert res.balance("vac") == D("56.00")
    # the forfeit is posted before the new grant on the same day
    assert [ln.kind for ln in res.lines if ln.date == date(2025, 1, 1)] == ["carryover_forfeit", "grant"]


def test_use_it_or_lose_it_on_anniversary_year():
    # carryover 0, anniversary basis, hire 2024-03-15: 4/period accrues; on 2025-03-15 everything goes
    b = bucket(carryover_max=D(0), year_basis="anniversary")
    res = run(b, emp(date(2024, 3, 15)), date(2025, 3, 15))
    f = kinds(res, "carryover_forfeit")
    assert len(f) == 1 and f[0].date == date(2025, 3, 15) and f[0].balance == 0
    assert "use-it-or-lose-it" in f[0].explanation


def test_annual_accrual_max_resets_each_year():
    # 4/period, annual limit 10: Jan 17 4, Jan 31 4, Feb 14 2 (limit), then 0 for the rest of 2025
    b = bucket(annual_accrual_max=D(10))
    res = run(b, emp(date(2025, 1, 4)), date(2026, 1, 1))
    assert res.balance("vac") == D("10.00")
    assert sum(ln.lost for ln in res.lines) > 0
    # the Dec 20..Jan 2 period is paid 2026-01-02, so it counts against the 2026 limit: 4 more
    res = run(b, emp(date(2025, 1, 4)), date(2026, 1, 2))
    assert res.balance("vac") == D("14.00")


# --- proration, waiting, usage ---------------------------------------------------------------------

def test_part_time_proration():
    # scheduled 20 of 40 -> FTE 0.5 -> 4 x 0.5 = 2.00 per period
    res = run(bucket(), emp(date(2025, 1, 4), status="part_time", sched=D(20)), date(2025, 1, 17))
    assert res.balance("vac") == D("2.00")
    assert "FTE 0.5" in res.lines[0].explanation


def test_waiting_period_partial():
    # hire Jan 4, 30-day wait -> eligible Feb 3. Feb 1..14 period: Feb 3..14 = 12 days -> 4 x 12/14 = 3.428... -> 3.43
    res = run(bucket(waiting_period_days=30), emp(date(2025, 1, 4)), date(2025, 2, 14))
    assert [(ln.date, ln.hours) for ln in res.lines] == [(date(2025, 2, 14), D("3.43"))]


def test_negative_floor_flags_overdraft_but_posts_it():
    # balance 4 after Jan 17; leave 16 -> -12 is below floor -8: posted (it happened) and flagged
    res = run(bucket(negative_floor=D(-8)), emp(date(2025, 1, 4)), date(2025, 1, 20), leaves=[LeaveRow("E1", "vac", date(2025, 1, 20), D(16))])
    u = kinds(res, "usage")[0]
    assert u.balance == D("-12.00") and "exceeds_negative_allowance" in u.flags
    ok = run(bucket(negative_floor=D(-16)), emp(date(2025, 1, 4)), date(2025, 1, 20), leaves=[LeaveRow("E1", "vac", date(2025, 1, 20), D(16))])
    assert kinds(ok, "usage")[0].flags == []


def test_pending_leave_is_ignored_unless_asked():
    leave = [LeaveRow("E1", "vac", date(2025, 1, 20), D(2), "pending")]
    assert run(bucket(), emp(date(2025, 1, 4)), date(2025, 1, 20), leaves=leave).balance("vac") == D("4.00")


# --- termination -----------------------------------------------------------------------------------

def test_termination_payout_includes_final_partial_period():
    # Jan 17: 4.00. Final period Jan 18..31, terminated Jan 24: 7 of 14 days -> 2.00, posted on Jan 24.
    # Balance 6.00, paid out at $20 = $120.00
    res = run(bucket(payout_on_termination=True), emp(date(2025, 1, 4), term=date(2025, 1, 24)), date(2025, 3, 1))
    acc = kinds(res, "accrual")
    assert (acc[-1].date, acc[-1].hours) == (date(2025, 1, 24), D("2.00"))
    pay = kinds(res, "payout")[0]
    assert pay.hours == D("-6.00") and pay.balance == 0 and "$120.00" in pay.explanation


def test_termination_without_payout_keeps_balance():
    res = run(bucket(payout_on_termination=False), emp(date(2025, 1, 4), term=date(2025, 1, 24)), date(2025, 3, 1))
    assert kinds(res, "termination")[0].hours == 0
    assert res.balance("vac") == D("6.00")


# --- leap years ------------------------------------------------------------------------------------

def test_leap_february_monthly_partial():
    # 10/month. Hire 2024-02-15: Feb 15..29 = 15 of 29 days -> 10 x 15/29 = 5.1724... -> 5.17
    b = bucket("monthly", [Tier(0, hours=D(10))])
    assert run(b, emp(date(2024, 2, 15)), date(2024, 2, 29)).balance("vac") == D("5.17")
    # 2025 is not a leap year: Feb 15..28 = 14 of 28 -> 5.00
    assert run(b, emp(date(2025, 2, 15)), date(2025, 2, 28)).balance("vac") == D("5.00")


def test_leap_year_front_load_proration_uses_366_days():
    # hire 2024-07-01: Jul 1..Dec 31 = 31+31+30+31+30+31 = 184 of 366 -> 80 x 184/366 = 40.2185... -> 40.22
    b = bucket("front_load", [Tier(0, hours=D(80))])
    assert run(b, emp(date(2024, 7, 1)), date(2024, 12, 31)).balance("vac") == D("40.22")


def test_feb_29_hire_anniversary_rolls_on_feb_28():
    b = bucket("front_load", [Tier(0, hours=D(24))], year_basis="anniversary", carryover_max=D(0))
    res = run(b, emp(date(2024, 2, 29)), date(2025, 3, 1))
    assert [ln.date for ln in res.lines] == [date(2024, 2, 29), date(2025, 2, 28), date(2025, 2, 28)]
    assert res.balance("vac") == D("24.00")


# --- biweekly 26 vs 27 pay-date years --------------------------------------------------------------

P27 = Payroll(biweekly_anchor=date(2027, 1, 1))


def test_fixed_per_period_gives_27_accruals_in_a_27_pay_date_year():
    # hire 2026-12-19 = start of the period paid 2027-01-01. 2027 has 27 pay dates: 27 x 4 = 108
    res = run(bucket(), emp(date(2026, 12, 19)), date(2027, 12, 31), payroll=P27)
    assert len(kinds(res, "accrual")) == 27 and res.balance("vac") == D("108.00")


def test_annual_hours_split_over_27_pay_dates():
    # annual 104 / 27 = 3.851851... -> 3.85 per pay date at 0.01; 27 x 3.85 = 103.95 (rounding drift is visible)
    b = bucket(tiers=[Tier(0, annual_hours=D(104))])
    res = run(b, emp(date(2026, 12, 19)), date(2027, 12, 31), payroll=P27)
    assert res.balance("vac") == D("103.95")
    assert "/ 27 periods in 2027" in res.lines[0].explanation


def test_annual_hours_split_over_26_pay_dates():
    # 2026 has 26 pay dates (Jan 2..Dec 18): 104 / 26 = 4.00 each, 26 x 4 = 104.00
    b = bucket(tiers=[Tier(0, annual_hours=D(104))])
    res = run(b, emp(date(2025, 12, 20)), date(2026, 12, 31), payroll=P27)
    assert len(kinds(res, "accrual")) == 26 and res.balance("vac") == D("104.00")


# --- ledger explanations ---------------------------------------------------------------------------

def test_every_line_names_a_rule_and_explains_itself():
    b = bucket(cap=D(10), carryover_max=D(5), payout_on_termination=True)
    res = run(b, emp(date(2024, 11, 1), term=date(2025, 3, 3)), date(2025, 6, 1), leaves=[LeaveRow("E1", "vac", date(2025, 2, 10), D(3))])
    assert {ln.kind for ln in res.lines} >= {"accrual", "usage", "carryover_forfeit", "payout"}
    for ln in res.lines:
        assert ln.rule.startswith("vac/") and len(ln.explanation) > 15


def test_decimal_balances_are_exact_sums_of_lines():
    b = bucket(tiers=[Tier(0, hours=D("3.08"))])
    res = run(b, emp(date(2025, 1, 4)), date(2025, 12, 31))
    total = sum((ln.hours for ln in res.lines), Decimal(0))
    assert total == res.balance("vac") == D("3.08") * len(res.lines)
