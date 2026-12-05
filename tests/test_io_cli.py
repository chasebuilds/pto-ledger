from __future__ import annotations

import csv
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from pto_ledger.cli import main
from pto_ledger.dataio import InputError, read_roster, safe_cell, write_csv
from pto_ledger.reports import load_dataset, project

ROOT = Path(__file__).resolve().parents[1]
EM_DASH = chr(0x2014)


@pytest.fixture(scope="module")
def data(tmp_path_factory) -> Path:
    d = tmp_path_factory.mktemp("data")
    assert main(["generate", "--out", str(d), "--employees", "12", "--seed", "3"]) == 0
    return d


def test_safe_cell_defuses_formulas_but_keeps_numbers():
    assert safe_cell("=HYPERLINK(1)") == "'=HYPERLINK(1)"
    assert safe_cell("+1+1") == "'+1+1"
    assert safe_cell("@SUM(A1)") == "'@SUM(A1)"
    assert safe_cell("-8.00") == "-8.00"
    assert safe_cell("-x") == "'-x"
    assert safe_cell("plain") == "plain"
    assert safe_cell(Decimal(-8)) == Decimal(-8)


def test_csv_export_guard(tmp_path):
    p = tmp_path / "x.csv"
    write_csv(p, [{"a": "=cmd()", "b": Decimal("-4.50")}], ["a", "b"])
    rows = list(csv.reader(p.open(encoding="utf-8")))
    assert rows[1] == ["'=cmd()", "-4.50"]


def test_roster_validation(tmp_path):
    p = tmp_path / "roster.csv"
    p.write_text("employee_id,hire_date,pay_frequency,policy_group\nE1,2025-13-01,biweekly,g\n", encoding="utf-8")
    with pytest.raises(InputError, match="hire_date"):
        read_roster(p)
    p.write_text("employee_id,hire_date,pay_frequency,policy_group\nE1,2025-01-01,fortnightly,g\n", encoding="utf-8")
    with pytest.raises(InputError, match="pay_frequency"):
        read_roster(p)
    p.write_text("﻿Employee_ID,Hire_Date,Pay_Frequency,Policy_Group,Status\nE1,2025-01-01,biweekly,g,Part-Time\n", encoding="utf-8")
    e = read_roster(p)[0]
    assert e.status == "part_time" and e.hire_date == date(2025, 1, 1)


def test_xlsx_roster_round_trip(tmp_path):
    openpyxl = pytest.importorskip("openpyxl")
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["employee_id", "hire_date", "pay_frequency", "policy_group", "scheduled_hours"])
    ws.append(["E9", date(2024, 5, 6), "weekly", "g", 32])
    wb.save(tmp_path / "roster.xlsx")
    e = read_roster(tmp_path / "roster.xlsx")[0]
    assert (e.employee_id, e.hire_date, e.scheduled_hours) == ("E9", date(2024, 5, 6), Decimal(32))


def test_generated_data_is_synthetic(data):
    rows = list(csv.DictReader((data / "roster.csv").open(encoding="utf-8")))
    assert all(r["name"].startswith("Employee ") and r["employee_id"].startswith("E") for r in rows)


def test_run_writes_every_format(data, tmp_path):
    out = tmp_path / "out dir with spaces"
    assert main(["run", "--data", str(data), "--as-of", "2026-11-30", "--out", str(out)]) == 0
    for name in ("balances.csv", "ledger.csv", "cap_warnings.csv", "forfeitures.csv", "flags.csv", "liability.csv", "policy_lint.csv", "report.json", "report.html"):
        assert (out / name).exists(), name
    rep = json.loads((out / "report.json").read_text(encoding="utf-8"))
    assert rep["as_of"] == "2026-11-30" and rep["ledger"]
    html = (out / "report.html").read_text(encoding="utf-8")
    assert "http://" not in html and "https://" not in html and "__DATA__" not in html
    assert "</script>" not in html.split('<script id="data"')[1].split("</script>")[0]
    pytest.importorskip("openpyxl")
    assert (out / "pto_ledger.xlsx").exists()


def test_balances_match_ledger_and_liability_rule(data):
    ds = load_dataset(data)
    from pto_ledger.reports import balance_rows, run_all

    as_of = date(2026, 11, 30)
    res = run_all(ds, as_of)
    for r in balance_rows(ds, res, as_of):
        lines = [ln for ln in res[r["employee_id"]].lines if ln.bucket == r["bucket"]]
        assert r["balance"] == sum((ln.hours for ln in lines), Decimal(0))
        if r["liability"]:
            assert r["active"] and r["payout_on_termination"] and r["balance"] > 0


def test_project_what_if(data):
    ds = load_dataset(data)
    eid = next(e.employee_id for e in ds.roster if e.termination_date is None and e.hire_date < date(2025, 1, 1))
    from pto_ledger.models import LeaveRow

    as_of, target = date(2026, 11, 30), date(2027, 6, 30)
    base = project(ds, eid, target, as_of)
    big = project(ds, eid, target, as_of, [LeaveRow(eid, "vacation", date(2027, 2, 1), Decimal(500))])
    v0 = next(b for b in base["buckets"] if b["bucket"] == "vacation")
    v1 = next(b for b in big["buckets"] if b["bucket"] == "vacation")
    assert v1["projected_with_requests"] == v0["projected_with_requests"] - 500
    assert big["verdict"] != "fits" and v1["breaches_floor"]
    assert main(["project", eid, "2027-06-30", "--data", str(data), "--as-of", "2026-11-30", "--request", "vacation:2027-02-01:500"]) == 1


def test_lint_cli_exit_codes(tmp_path, capsys):
    good = tmp_path / "good.toml"
    good.write_text('[groups.g.buckets.v]\nmethod = "monthly"\ncap = 80\ntiers = [{ min_years = 0, hours = 8 }]\n', encoding="utf-8")
    assert main(["lint-policy", str(good)]) == 0
    bad = tmp_path / "bad.toml"
    bad.write_text('[groups.g.buckets.v]\nmethod = "monthly"\ncapp = 80\ntiers = [{ min_years = 0, hours = 8 }]\n', encoding="utf-8")
    assert main(["lint-policy", str(bad)]) == 1
    assert "PL001" in capsys.readouterr().out


def test_run_refuses_policy_with_errors(data, tmp_path, capsys):
    bad = tmp_path / "bad.toml"
    bad.write_text('[groups.office.buckets.v]\nmethod = "nope"\ntiers = [{ min_years = 0, hours = 8 }]\n', encoding="utf-8")
    assert main(["run", "--data", str(data), "--policy", str(bad), "--as-of", "2026-01-01", "--out", str(tmp_path / "o")]) == 2
    assert "PL002" in capsys.readouterr().err


def test_eval_small_has_no_mismatches(capsys):
    assert main(["eval", "--scenarios", "60", "--seed", "11"]) == 0
    out = capsys.readouterr().out
    assert "| all |" in out and "| NO |" not in out


def test_no_em_dashes_in_repo():
    hits = []
    skip = {".git", ".venv", "venv", "out", "build", "dist", "__pycache__", ".pytest_cache", ".ruff_cache"}
    for p in ROOT.rglob("*"):
        rel = p.relative_to(ROOT).parts
        if any(part in skip or part.endswith(".egg-info") for part in rel):
            continue
        text_file = p.is_file() and p.suffix in {".py", ".md", ".toml", ".html", ".yml", ".csv", ".txt"}
        if text_file and EM_DASH in p.read_text(encoding="utf-8", errors="ignore"):
            hits.append(str(p))
    assert hits == []
