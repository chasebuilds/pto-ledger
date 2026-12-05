"""Command line: generate, run, project, lint-policy, eval."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pto_ledger import __version__
from pto_ledger.dataio import InputError, read_roster, to_jsonable, write_csv, write_json
from pto_ledger.models import LeaveRow, fmt_hours
from pto_ledger.policy import PolicyError, lint, load_policy_file

BALANCE_COLS = ["employee_id", "name", "policy_group", "status", "active", "bucket", "method", "balance", "cap", "pct_of_cap",
                "lost_to_limits_this_year", "pay_rate", "payout_on_termination", "liability"]
LEDGER_COLS = ["date", "employee_id", "bucket", "kind", "hours", "balance", "lost", "flags", "rule", "explanation"]
CAP_COLS = ["employee_id", "name", "bucket", "level", "balance", "cap", "lost_to_limits_this_year", "message"]
FORFEIT_COLS = ["employee_id", "name", "bucket", "forfeit_on", "days_left", "projected_balance", "carryover_max", "forfeit_hours", "value"]
FLAG_COLS = ["employee_id", "bucket", "date", "flag", "hours", "balance", "explanation"]
LIAB_COLS = ["bucket", "employees", "hours", "liability"]
LINT_COLS = ["rule", "severity", "where", "message"]


def _date(s: str) -> date:
    try:
        return date.fromisoformat(s)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD, got {s!r}") from e


def _request(s: str) -> LeaveRow:
    parts = s.split(":")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError(f"expected bucket:YYYY-MM-DD:hours, got {s!r}")
    try:
        hours = Decimal(parts[2])
    except InvalidOperation as e:
        raise argparse.ArgumentTypeError(f"hours must be a number in {s!r}") from e
    if not hours.is_finite() or hours <= 0:
        raise argparse.ArgumentTypeError(f"hours must be > 0 in {s!r}")
    return LeaveRow("", parts[0], _date(parts[1]), hours, "approved", "what-if request")


def _data_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--data", type=Path, help="folder holding roster.csv, hours.csv, leave.csv, adjustments.csv, policies.toml")
    p.add_argument("--roster", type=Path, help="roster CSV or xlsx (overrides --data)")
    p.add_argument("--hours", type=Path, help="hours worked per pay period, CSV or xlsx")
    p.add_argument("--leave", type=Path, help="leave taken and requested, CSV or xlsx")
    p.add_argument("--adjustments", type=Path, help="manual adjustments, CSV or xlsx")
    p.add_argument("--policy", type=Path, help="policies TOML")


def _load(a):
    from pto_ledger.reports import load_dataset

    return load_dataset(a.data, a.roster, a.hours, a.leave, a.adjustments, a.policy)


def _print_table(rows: list[list[str]]) -> None:
    if not rows:
        return
    widths = [max(len(str(r[i])) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(str(c).ljust(w) for c, w in zip(r, widths, strict=False)).rstrip())


def cmd_generate(a) -> int:
    from pto_ledger.generate import generate

    stats = generate(a.out, a.employees, a.seed)
    print(f"wrote synthetic data to {a.out}: " + ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in stats.items()))
    return 0


def cmd_run(a) -> int:
    from pto_ledger import reports as R

    ds = _load(a)
    as_of = a.as_of or date.today()
    results = R.run_all(ds, as_of)
    bal = R.balance_rows(ds, results, as_of)
    caps = R.cap_warnings(ds, bal)
    forfeits = R.forfeiture_rows(ds, as_of)
    flags = R.flag_rows(results)
    liab = R.liability_summary(bal)
    ledger = R.ledger_rows(results)
    lint_rows = [f.to_dict() for f in ds.findings]
    formats = {f.strip() for f in a.format.split(",") if f.strip()}
    unknown = formats - {"csv", "json", "xlsx", "html"}
    if unknown:
        raise InputError(f"unknown format(s): {', '.join(sorted(unknown))}")
    out: Path = a.out
    out.mkdir(parents=True, exist_ok=True)
    tables = {"balances": (BALANCE_COLS, bal), "ledger": (LEDGER_COLS, ledger), "cap_warnings": (CAP_COLS, caps),
              "forfeitures": (FORFEIT_COLS, forfeits), "flags": (FLAG_COLS, flags), "liability": (LIAB_COLS, liab), "policy_lint": (LINT_COLS, lint_rows)}
    written = []
    if "csv" in formats:
        for name, (cols, rows) in tables.items():
            write_csv(out / f"{name}.csv", rows, cols)
            written.append(f"{name}.csv")
    if "json" in formats:
        write_json(out / "report.json", {"as_of": as_of, **{k: v[1] for k, v in tables.items()}})
        written.append("report.json")
    if "xlsx" in formats:
        try:
            from pto_ledger.dataio import write_xlsx

            write_xlsx(out / "pto_ledger.xlsx", tables)
            written.append("pto_ledger.xlsx")
        except ImportError:
            print("note: xlsx skipped, install the extra: pip install 'pto-ledger[xlsx]'", file=sys.stderr)
    if "html" in formats:
        from pto_ledger.html_report import render

        (out / "report.html").write_text(render(ds, results, as_of, bal, caps, forfeits, flags, liab), encoding="utf-8")
        written.append("report.html")
    active = {r["employee_id"] for r in bal if r["active"]}
    total = next((r for r in liab if r["bucket"] == "TOTAL"), None)
    print(f"as of {as_of}: {len(results)} employees on file, {len(active)} active, {len(ledger)} ledger lines")
    print(f"payout liability: ${total['liability'] if total else Decimal('0.00')} over {fmt_hours(total['hours']) if total else '0.00'}h")
    print(f"cap warnings: {len(caps)}  upcoming forfeitures: {len(forfeits)}  flags: {len(flags)}  policy notes: {len(lint_rows)}")
    print(f"wrote {', '.join(written)} to {out}")
    return 0


def cmd_project(a) -> int:
    from pto_ledger import reports as R

    ds = _load(a)
    as_of = a.as_of or R.latest_hours_date(ds) or date.today()
    reqs = [LeaveRow(a.employee, r.bucket, r.date, r.hours, r.status, r.note) for r in a.request]
    res = R.project(ds, a.employee, a.date, as_of, reqs, include_pending=not a.no_pending)
    if a.json:
        res = dict(res)
        res["buckets"] = [{k: v for k, v in b.items() if k != "lines"} for b in res["buckets"]]
        print(json.dumps(to_jsonable(res), indent=2))
        return 0 if res["verdict"] == "fits" else 1
    print(f"{res['employee_id']} {res['name']}  as of {as_of}  projected to {a.date}")
    print("assumes scheduled hours for per-hour accrual after the as-of date; " + ("pending requests included" if not a.no_pending else "pending requests left out"))
    for r in reqs:
        print(f"what-if: {r.bucket} {r.date} {fmt_hours(r.hours)}h")
    rows = [["bucket", "now", "approved only", "with requests", "lowest (date)", "floor", "forfeits"]]
    for b in res["buckets"]:
        rows.append([b["bucket"], fmt_hours(b["balance_as_of"]), fmt_hours(b["projected_approved_only"]), fmt_hours(b["projected_with_requests"]),
                     f"{fmt_hours(b['lowest_balance'])} ({b['lowest_on'] or '-'})", fmt_hours(b["negative_floor"]),
                     ", ".join(f"{fmt_hours(f['hours'])}h on {f['date']}" for f in b["forfeits"]) or "-"])
    _print_table(rows)
    print(f"verdict: {res['verdict']}")
    if a.verbose:
        for b in res["buckets"]:
            for ln in b["lines"]:
                print(f"  {ln.date} {ln.bucket:<16} {ln.kind:<17} {fmt_hours(ln.hours):>9} {fmt_hours(ln.balance):>9}  {ln.explanation}")
    return 0 if res["verdict"] == "fits" else 1


def cmd_lint(a) -> int:
    pol, findings = load_policy_file(a.policy)
    if not any(f.severity == "error" for f in findings):
        findings += lint(pol, read_roster(a.roster) if a.roster else None)
    if a.json:
        print(json.dumps([f.to_dict() for f in findings], indent=2))
    else:
        for f in findings:
            print(f"{f.severity.upper():<8}{f.rule}  {f.where}: {f.message}")
        errors = sum(f.severity == "error" for f in findings)
        print(f"{len(findings)} finding(s), {errors} error(s)")
    return 1 if any(f.severity == "error" for f in findings) else 0


def cmd_eval(a) -> int:
    from pto_ledger.evaluate import format_mutants, format_table, mutation_check, run_eval

    r = run_eval(a.scenarios, a.seed)
    print(format_table(r))
    mut = None
    if not a.skip_mutants:
        mut = mutation_check(a.scenarios, a.seed)
        print()
        print("Sensitivity: the same check run against deliberately broken copies of the engine")
        print(format_mutants(mut))
    if a.json:
        write_json(a.json, {"eval": r, "mutants": mut})
    bad = r["rows"][-1]["mismatches"] or r["cap_breaks"] or (mut and not all(m["detected"] for m in mut))
    return 1 if bad else 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pto-ledger", description="PTO and leave accrual engine. Not legal or HR advice; policies are your data.")
    p.add_argument("--version", action="version", version=f"pto-ledger {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="write a synthetic example dataset (invented employees only)")
    g.add_argument("--out", type=Path, default=Path("examples"))
    g.add_argument("--employees", type=int, default=24)
    g.add_argument("--seed", type=int, default=7)
    g.set_defaults(fn=cmd_generate)

    r = sub.add_parser("run", help="build every ledger and write balances, warnings, liability and the audit trail")
    _data_args(r)
    r.add_argument("--as-of", type=_date, help="report date, YYYY-MM-DD (default today)")
    r.add_argument("--out", type=Path, default=Path("out"))
    r.add_argument("--format", default="csv,json,xlsx,html", help="comma list of csv,json,xlsx,html")
    r.set_defaults(fn=cmd_run)

    pr = sub.add_parser("project", help="projected balance at a future date, optionally with what-if requests")
    pr.add_argument("employee")
    pr.add_argument("date", type=_date)
    _data_args(pr)
    pr.add_argument("--as-of", type=_date, help="last date of actual data (default: latest hours row)")
    pr.add_argument("--request", type=_request, action="append", default=[], metavar="BUCKET:DATE:HOURS",
                    help="what-if leave request, e.g. vacation:2027-03-08:24 (repeatable)")
    pr.add_argument("--no-pending", action="store_true", help="leave pending requests from leave.csv out of the scenario")
    pr.add_argument("--json", action="store_true")
    pr.add_argument("-v", "--verbose", action="store_true", help="print the projected ledger lines")
    pr.set_defaults(fn=cmd_project)

    li = sub.add_parser("lint-policy", help="check a policy file for errors and contradictory settings")
    li.add_argument("policy", type=Path)
    li.add_argument("--roster", type=Path, help="also check that every roster policy_group exists")
    li.add_argument("--json", action="store_true")
    li.set_defaults(fn=cmd_lint)

    ev = sub.add_parser("eval", help="differential check: event engine vs an independent day-by-day simulator")
    ev.add_argument("--scenarios", type=int, default=400)
    ev.add_argument("--seed", type=int, default=2026)
    ev.add_argument("--skip-mutants", action="store_true", help="skip the injected-bug sensitivity run")
    ev.add_argument("--json", type=Path)
    ev.set_defaults(fn=cmd_eval)
    return p


def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    try:
        return a.fn(a)
    except PolicyError as e:
        for f in e.findings:
            if f.severity == "error":
                print(f"policy error {f.rule} {f.where}: {f.message}", file=sys.stderr)
        return 2
    except (InputError, FileNotFoundError, KeyError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

