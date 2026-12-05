# pto-ledger

A PTO and leave accrual engine for small businesses and bookkeepers. You give it a roster, hours worked, leave taken and your leave policies written in TOML. It builds an event ledger for every employee and every leave bucket (vacation, sick, floating holiday, anything you name), and every line of that ledger says which rule produced it and shows the arithmetic. From the ledger it reports balances on any date, projected balances with what-if requests, cap warnings, upcoming year-end forfeitures, payout liability for the books, and a full audit trail.

Pure Python standard library. `openpyxl` is optional, for xlsx input and the xlsx workbook.

> **Not legal or HR advice.** PTO and sick leave laws differ by jurisdiction (country, state, city). Some places require unused vacation to be paid out at termination, some ban use-it-or-lose-it policies, some require sick leave to accrue at a minimum rate or allow carryover up to a minimum, and the rules change. This tool does not encode any jurisdiction's law and does not check your policy against one. Policies are your data: the engine applies exactly the rules in your TOML file, nothing more. Have your policy reviewed by someone qualified where your employees work. No law or regulation is cited in this README because none was researched for it.

![Overview of the HTML report](docs/overview.png)

## Quickstart

```sh
python -m pip install -e ".[xlsx]"

# synthetic example data (invented employees "Employee 0001" ...) - examples/ already holds a copy
pto-ledger generate --out examples --employees 24 --seed 7

# check the policy file
pto-ledger lint-policy examples/policies.toml --roster examples/roster.csv

# build every ledger and write CSV, JSON, an xlsx workbook and the HTML report
pto-ledger run --data examples --as-of 2026-11-30 --out out

# what happens to E0002's balances if a 40-hour vacation request on 2027-03-08 is approved?
pto-ledger project E0002 2027-06-30 --data examples --request vacation:2027-03-08:40

# differential check against an independent day-by-day simulator
pto-ledger eval
```

`python -m pto_ledger ...` works the same way as `pto-ledger ...`.

Sample `project` output:

```
E0002 Employee 0002  as of 2026-11-30  projected to 2027-06-30
assumes scheduled hours for per-hour accrual after the as-of date; pending requests included
what-if: vacation 2027-03-08 40.00h
bucket            now     approved only  with requests  lowest (date)       floor   forfeits
vacation          148.00  140.00         100.00         60.00 (2027-03-08)  -16.00  78.00h on 2027-01-01
sick              50.117  65.8574        65.8574        40.00 (2027-01-01)  0.00    12.00h on 2027-01-01
floating_holiday  6.00    12.00          12.00          0.00 (2027-01-01)   0.00    6.00h on 2027-01-01
verdict: fits
```

`project` exits 1 when the scenario would push a balance below the policy's negative-balance floor. `-v` prints the projected ledger lines.

## Inputs

All files are CSV (UTF-8, a BOM is fine) or xlsx (first sheet, header row). Column names are case-insensitive. `--data DIR` picks up the default file names below; `--roster`, `--hours`, `--leave`, `--adjustments` and `--policy` override any of them.

| File | Columns |
|---|---|
| `roster.csv` | `employee_id`, `name` (optional), `hire_date`, `termination_date` (blank if active), `status` (`full_time` or `part_time`), `scheduled_hours` (per week, default 40), `pay_frequency` (`weekly`, `biweekly`, `semimonthly`, `monthly`), `policy_group`, `pay_rate` (hourly, used for liability) |
| `hours.csv` | `employee_id`, `period_end`, `hours_worked` (for `per_hour` accrual; a row is assigned to the pay period that contains its date) |
| `leave.csv` | `employee_id`, `bucket`, `date`, `hours`, `status` (`approved`, `pending`, `denied`), `note` |
| `adjustments.csv` | `employee_id`, `bucket`, `date`, `hours` (signed), `note` |
| `policies.toml` | see below |

Dates are `YYYY-MM-DD`. Hours are decimals. Leave dated outside employment, or in a bucket the employee's group does not have, is ignored and listed in the flags report.

## Policies (TOML)

```toml
[payroll]
biweekly_anchor = 2025-01-03   # biweekly periods end on this date + 14k days
weekly_anchor = 2025-01-03     # weekly periods end on this date + 7k days

[groups.office]
full_time_hours = 40           # FTE for part-time proration = scheduled_hours / full_time_hours

[groups.office.buckets.vacation]
method = "per_period"
year_basis = "calendar"
waiting_period_days = 90
cap = 160
carryover_max = 80
negative_floor = -16
payout_on_termination = true
rounding_increment = "0.01"
rounding_mode = "half_up"
tiers = [
  { min_years = 0, annual_hours = 80 },
  { min_years = 3, annual_hours = 120, effective_to = 2025-12-31 },
  { min_years = 3, annual_hours = 128, effective_from = 2026-01-01 },
  { min_years = 5, annual_hours = 160 },
]
```

The full sample is `examples/policies.toml` (three buckets for an office group, two for a field group).

| Key | Meaning | Default |
|---|---|---|
| `method` | `per_period` (every pay period), `per_hour` (per hour worked), `front_load` (a grant at each policy-year start), `monthly` (calendar months, whatever the pay frequency) | required |
| `tiers` | array of `{min_years or min_months, hours or annual_hours, effective_from, effective_to, label}` | required |
| `per_hours` | `per_hour` only: earn `hours` for every `per_hours` worked (`hours = 1`, `per_hours = 30` is 1 per 30) | none |
| `year_basis` | `calendar` (Jan 1) or `anniversary` (hire date) | `calendar` |
| `waiting_period_days` | no accrual before hire + this many days | 0 |
| `use_after_days` | leave before hire + this many days is flagged (still posted) | 0 |
| `cap` | balance cap; accrual stops at the cap and the shortfall is recorded as `lost` | none |
| `annual_accrual_max` | most hours that can accrue in one policy year | none |
| `carryover_max` | at each policy-year start, balance above this is forfeited; `0` is use-it-or-lose-it | none (unlimited) |
| `negative_floor` | lowest balance leave may reach (`-16` allows 16 hours negative); breaches are flagged | 0 |
| `payout_on_termination` | pay out a positive balance on the termination date; also decides whether the bucket counts toward liability | false |
| `rounding_increment`, `rounding_mode` | per-line rounding; modes `half_up`, `half_even`, `down`, `up` | `0.01`, `half_up` |
| `prorate_part_time` | scale accrual by FTE for `part_time` employees (ignored by `per_hour`) | true |
| `prorate_first_year` | `front_load`: prorate the grant when eligibility starts mid-year | true |

Tier amounts: `hours` means per period (`per_period`), per month (`monthly`), per year (`front_load`) or per `per_hours` worked (`per_hour`). `annual_hours` (for `per_period` and `monthly`) is divided by the number of pay dates in that calendar year (26 or 27 for biweekly, 52 or 53 for weekly) or by 12. A tier applies once the employee has `min_years` / `min_months` of service and the date is inside its optional effective window; when several apply, the one with the most service wins, then the later `effective_from`.

## How the ledger is built

Each employee and bucket gets one ordered stream of events. Events on the same day run in this order:

1. **rollover** at a policy-year start: the carryover limit forfeits the excess (`carryover_forfeit` line) and the annual accrual counter resets
2. **grant** for `front_load`: full at each year start, prorated on a mid-year eligibility date by days left in the year / days in that year
3. **adjustment**
4. **usage** (approved leave; `pending` only in projections)
5. **accrual** on the period end, or on the termination date for the final partial period
6. **termination**: a `payout` line when the policy pays out a positive balance, else a zero `termination` line

**Day weighting.** A period's accrual is the sum over its days of (tier rate on that day) / (days in the period), counting only eligible days (after the waiting period, up to termination). A hire on day 8 of a 14-day period gets 7/14 of the period amount; a tier anniversary on day 7 splits the period 6 days at the old rate and 8 at the new one. The engine does not loop over days: it cuts the period at the dates where something changes and multiplies.

**Exact arithmetic, one rounding.** Amounts are computed as exact fractions (`160/12` stays `40/3`) and rounded once per ledger line to the bucket's increment. Then the annual limit is applied, then the cap. Balances are exact `Decimal` sums of the posted lines. With `rounding_increment = "0.01"`, `annual_hours = 104` over a 27-pay-date year posts 3.85 per period and totals 103.95; use `"0.0001"` if that drift matters to you.

**Pay periods.** Weekly and biweekly periods end on the anchor plus multiples of 7 or 14 days; semimonthly periods are the 1st to 15th and the 16th to month end; monthly periods are calendar months. The engine treats the period end as the accrual date (it does not model a pay date that lags the period end). A period still in progress on the `--as-of` date has not posted yet.

**Dates.** Months and anniversaries clamp to the month end: a Feb 29 hire's anniversary is Feb 28 in common years, and a Jan 31 hire reaches one month of service on Feb 28 (29).

**Projections** use approved leave, plus pending leave and `--request` lines in the scenario, and assume scheduled hours (`scheduled_hours x period days / 7`) for `per_hour` periods after the as-of date that have no hours row. Before the as-of date, a missing hours row means zero hours.

Example ledger lines (CSV, abbreviated):

```
2017-07-28,E0001,sick,accrual,1.8786,...,"per_hour: 65.75h worked x (tier >=0y 1.00h x 12d) / 14d / 30.00h = 1.878571; rounded to 0.0001 half_up = 1.8786; credited 1.8786h"
2017-07-17,E0001,floating_holiday,grant,7.25,...,"front-load grant, tier >=0y 16.00h/year x 168/365 days left in the year = 7.364384; rounded to 0.25 down = 7.25; credited 7.25h"
2019-01-01,E0001,sick,carryover_forfeit,-12.9622,...,"calendar year starts 2019-01-01: carryover limit 40.00h; 52.9622h on hand, 12.9622h forfeited"
2026-07-03,E0001,vacation,payout,-150.10,...,"terminated 2026-07-03; payout_on_termination = true; 150.10h x rate 21.85 = $3279.69"
```

## Outputs

`pto-ledger run --out DIR --format csv,json,xlsx,html` (all four by default):

| File | Contents |
|---|---|
| `balances.csv` | balance per employee and bucket on the as-of date, cap, % of cap, hours lost to limits this policy year, liability |
| `ledger.csv` | the audit trail: every line with date, kind, signed hours, running balance, hours lost, flags, rule id and explanation |
| `cap_warnings.csv` | active employees at the cap (accrual stopped) or within 10% of it |
| `forfeitures.csv` | what the carryover limit would remove at each active employee's next policy-year start (projected with scheduled hours and approved leave) |
| `flags.csv` | leave below the negative floor, leave before `use_after_days`, negative balance at termination, ignored input rows |
| `liability.csv` | payout liability by bucket: positive balance x pay rate for active employees in buckets with `payout_on_termination = true` |
| `policy_lint.csv` | lint findings |
| `report.json` | all of the above in one file |
| `pto_ledger.xlsx` | one sheet per table (needs the `xlsx` extra) |
| `report.html` | self-contained report: overview, balances, per-employee ledger with a balance chart, warnings, policies. No external fonts, scripts or URLs; light and dark themes |

Text cells that start with `=`, `+`, `-`, `@`, tab or carriage return get a leading apostrophe in CSV and xlsx output, so a spreadsheet cannot run them as formulas. Plain numbers such as `-8.00` are left alone.

| Ledger | Warnings |
|---|---|
| ![Ledger view](docs/ledger.png) | ![Warnings view](docs/risks.png) |

Dark theme: [docs/overview-dark.png](docs/overview-dark.png). Policies view: [docs/policy.png](docs/policy.png).

## Policy lint

`pto-ledger lint-policy FILE [--roster ROSTER] [--json]` exits 1 when there is an error. `run` refuses a policy with errors.

| Rule | Severity | Finds |
|---|---|---|
| PL000 | error | TOML syntax error |
| PL001 | error | unknown key (catches typos such as `carry_over`) |
| PL002 | error | bad value: unknown method, rounding increment of 0, positive negative floor, `per_hour` without `per_hours`, tier with both or neither of `hours`/`annual_hours` |
| PL003 | warning | no open-ended tier at 0 months, so new hires can accrue nothing |
| PL004 | error | two tiers at the same service level with overlapping effective dates |
| PL005 | error | front-load grant larger than the cap |
| PL006 | warning | cap below the annual accrual with no carryover: savers stop accruing and lose the rest at year end |
| PL007 | warning | carryover limit not below the cap, so it never binds |
| PL008 | info | annual accrual limit below the annual accrual, so it binds every year |
| PL009 | info | no cap, carryover limit or annual limit: liability can grow without bound |
| PL010 | info | cap below the annual accrual (with some carryover) |
| PL011 | warning | waiting period over a year |
| PL012 | info | `prorate_part_time` set on `per_hour`, where it has no effect |
| PL013 | info | use allowed before accrual starts with no negative balance allowed |
| PL014 | error | tier `effective_to` before `effective_from` |
| PL015 | error | roster names a policy group the file does not define |

Annual accrual estimates in the lint assume 26 pay periods or 2,080 hours worked a year; the message says which.

## Eval: a consistency check, not a correctness proof

`pto-ledger eval` generates random employees and random policies (every method, both year bases, random tiers with effective windows, waiting periods, caps, carryover limits, annual limits, rounding increments and modes, part time, terminations, Feb 29 and Jan 31 hires, random hours, leave and adjustments) and compares the event engine with `simulate.py`, a separate implementation that walks every calendar day. The two share only the data classes. Balances are compared at every Jun 30 and Dec 31 and on the final date.

`pto-ledger eval` (400 employees, seed 2026), run on 2026-12-05:

| method | buckets | ledger lines | checkpoints | mismatches | max abs diff (h) |
|---|---:|---:|---:|---:|---:|
| per_period | 201 | 5695 | 892 | 0 | 0 |
| per_hour | 189 | 5618 | 879 | 0 | 0 |
| front_load | 206 | 1548 | 1012 | 0 | 0 |
| monthly | 216 | 3900 | 995 | 0 | 0 |
| all | 812 | 16761 | 3778 | 0 | 0 |

Accrual lines that pushed a balance over its cap: 0. A larger run (`--scenarios 2000 --seed 7`) compared 19,522 checkpoints over 97,344 ledger lines with 0 mismatches.

To show the check can see bugs, `eval` also runs it against deliberately broken copies of the engine:

| injected engine bug | checkpoints that disagree | max abs diff (h) | detected |
|---|---:|---:|---|
| tenure counted one day late | 629 of 3778 | 120.00 | yes |
| biweekly periods treated as weekly | 149 of 3778 | 141.90 | yes |
| rounding mode ignored (always half_even) | 601 of 3778 | 145 | yes |
| carryover limit not applied | 439 of 3778 | 371.0900 | yes |

What this does and does not show: two implementations of the same written rules agree. If the rules themselves are wrong for your business (or your jurisdiction), both implementations are wrong in the same way and the eval stays at zero. The first version of this check did find a real engine bug: decimal division made `160/12 x 0.75` come out as 9.999... and round `down` to 9.99, which is why accrual math now uses exact fractions. The hand-checked scenarios in `tests/test_engine.py` (arithmetic in the comments) are the other half of the evidence.

## Limits

- No jurisdiction's law is encoded or checked. Minimum sick-leave accrual, mandatory payout, carryover floors, notice rules and the like are your policy's job.
- Accrual posts on the period end date; pay-date lags, retro pay and mid-period rate changes from payroll are not modeled.
- Waiting periods only delay accrual; there is no "bank during the wait and release at the end" option.
- Front-load grants are not clawed back at termination, and grants are not prorated for part of a year at termination.
- A period that straddles a year start counts toward the annual limit of the year its period ends in.
- Usage is taken as given; there is no hour-of-day or holiday calendar, and leave requests are not split across buckets.
- One pay frequency, schedule and policy group per employee over their whole history. A mid-career change has to be modeled as a second employee id with an opening-balance adjustment.
- `hours_worked` rows must be supplied for `per_hour` buckets; a missing historical row counts as zero.
- The HTML report embeds the whole ledger; very large rosters make a large file.

## Development

```sh
python -m pip install -e ".[dev,xlsx]"
python -m ruff check .
python -m pytest -q
```

CI runs ruff and pytest on Ubuntu and Windows with Python 3.11 and 3.14. All data in `examples/` and in the tests is synthetic.

## Related projects

- [payroll-check](https://github.com/chasebuilds/payroll-check): payroll rules checker
- [sched-solve](https://github.com/chasebuilds/sched-solve): staff shift scheduler for small shops
- [shift-swap](https://github.com/chasebuilds/shift-swap): shift swap and pickup rules engine

## License

MIT, see [LICENSE](LICENSE).
