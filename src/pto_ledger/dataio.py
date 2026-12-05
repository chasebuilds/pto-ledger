"""Read roster, hours, leave and adjustment files (CSV or xlsx) and write CSV, JSON and xlsx outputs.

Every text cell written to CSV or xlsx goes through `safe_cell`, which defuses spreadsheet formula
injection: a value starting with = + - @ tab or carriage return gets a leading apostrophe, unless it
is a plain number such as -8.00.
"""

from __future__ import annotations

import csv
import json
import re
from collections.abc import Iterable
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from pto_ledger.models import FREQUENCIES, STATUSES, Adjustment, Employee, HoursRow, LeaveRow

NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
DANGER = ("=", "+", "-", "@", "\t", "\r")


class InputError(ValueError):
    pass


def safe_cell(value):
    if isinstance(value, str) and value.startswith(DANGER) and not NUMBER.match(value):
        return "'" + value
    return value


# reading ----------------------------------------------------------------------

def _rows(path: Path) -> list[dict[str, str]]:
    if path.suffix.lower() == ".xlsx":
        try:
            from openpyxl import load_workbook
        except ImportError as e:  # pragma: no cover - exercised only without the extra
            raise InputError(f"{path.name}: reading xlsx needs the xlsx extra (pip install 'pto-ledger[xlsx]')") from e
        wb = load_workbook(path, read_only=True, data_only=True)
        it = wb.worksheets[0].iter_rows(values_only=True)
        head = [str(h).strip().lower() if h is not None else "" for h in next(it, [])]
        out = []
        for r in it:
            if r is None or all(v is None or str(v).strip() == "" for v in r):
                continue
            out.append({h: _cell_text(v) for h, v in zip(head, r, strict=False) if h})
        wb.close()
        return out
    with path.open(newline="", encoding="utf-8-sig") as f:
        rd = csv.DictReader(f)
        rd.fieldnames = [(h or "").strip().lower() for h in rd.fieldnames or []]
        return [{k: (v or "").strip() for k, v in r.items() if k} for r in rd if any((v or "").strip() for v in r.values() if isinstance(v, str))]


def _cell_text(v) -> str:
    if v is None:
        return ""
    if hasattr(v, "date") and callable(v.date):
        return v.date().isoformat()
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _need(row: dict, key: str, where: str) -> str:
    v = row.get(key, "")
    if v == "":
        raise InputError(f"{where}: missing {key}")
    return v


def _d(v: str, where: str, key: str) -> date:
    try:
        return date.fromisoformat(v)
    except ValueError as e:
        raise InputError(f"{where}: {key} must be YYYY-MM-DD, got {v!r}") from e


def _n(v: str, where: str, key: str) -> Decimal:
    try:
        d = Decimal(v)
    except InvalidOperation as e:
        raise InputError(f"{where}: {key} must be a number, got {v!r}") from e
    if not d.is_finite():
        raise InputError(f"{where}: {key} must be finite")
    return d


def read_roster(path: str | Path) -> list[Employee]:
    p = Path(path)
    out, seen = [], set()
    for i, r in enumerate(_rows(p), start=2):
        where = f"{p.name}:{i}"
        eid = _need(r, "employee_id", where)
        if eid in seen:
            raise InputError(f"{where}: duplicate employee_id {eid}")
        seen.add(eid)
        status = (r.get("status") or "full_time").lower().replace("-", "_").replace(" ", "_")
        if status not in STATUSES:
            raise InputError(f"{where}: status must be full_time or part_time, got {status!r}")
        freq = _need(r, "pay_frequency", where).lower()
        if freq not in FREQUENCIES:
            raise InputError(f"{where}: pay_frequency must be one of {', '.join(FREQUENCIES)}, got {freq!r}")
        hire = _d(_need(r, "hire_date", where), where, "hire_date")
        term = _d(r["termination_date"], where, "termination_date") if r.get("termination_date") else None
        if term and term < hire:
            raise InputError(f"{where}: termination_date is before hire_date")
        sched = _n(r.get("scheduled_hours") or "40", where, "scheduled_hours")
        if sched <= 0:
            raise InputError(f"{where}: scheduled_hours must be > 0")
        out.append(Employee(eid, hire, freq, _need(r, "policy_group", where), status, sched, term,
                            _n(r.get("pay_rate") or "0", where, "pay_rate"), r.get("name", "")))
    return out


def read_hours(path: str | Path | None) -> list[HoursRow]:
    if path is None or not Path(path).exists():
        return []
    p = Path(path)
    out = []
    for i, r in enumerate(_rows(p), start=2):
        where = f"{p.name}:{i}"
        h = _n(_need(r, "hours_worked", where), where, "hours_worked")
        if h < 0:
            raise InputError(f"{where}: hours_worked cannot be negative")
        out.append(HoursRow(_need(r, "employee_id", where), _d(_need(r, "period_end", where), where, "period_end"), h))
    return out


def read_leave(path: str | Path | None) -> list[LeaveRow]:
    if path is None or not Path(path).exists():
        return []
    p = Path(path)
    out = []
    for i, r in enumerate(_rows(p), start=2):
        where = f"{p.name}:{i}"
        status = (r.get("status") or "approved").lower()
        if status not in ("approved", "pending", "denied"):
            raise InputError(f"{where}: status must be approved, pending or denied")
        h = _n(_need(r, "hours", where), where, "hours")
        if h <= 0:
            raise InputError(f"{where}: leave hours must be > 0")
        out.append(LeaveRow(_need(r, "employee_id", where), _need(r, "bucket", where), _d(_need(r, "date", where), where, "date"), h, status, r.get("note", "")))
    return out


def read_adjustments(path: str | Path | None) -> list[Adjustment]:
    if path is None or not Path(path).exists():
        return []
    p = Path(path)
    out = []
    for i, r in enumerate(_rows(p), start=2):
        where = f"{p.name}:{i}"
        out.append(Adjustment(_need(r, "employee_id", where), _need(r, "bucket", where), _d(_need(r, "date", where), where, "date"),
                              _n(_need(r, "hours", where), where, "hours"), r.get("note", "")))
    return out


# writing ----------------------------------------------------------------------

def _plain(v):
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (list, tuple)):
        return ";".join(str(x) for x in v)
    if v is None:
        return ""
    return v


def write_csv(path: Path, rows: Iterable[dict], columns: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(columns)
        for r in rows:
            w.writerow([safe_cell(_plain(r.get(c))) for c in columns])


def to_jsonable(v):
    if isinstance(v, dict):
        return {k: to_jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [to_jsonable(x) for x in v]
    if isinstance(v, Decimal):
        return format(v, "f")
    if isinstance(v, date):
        return v.isoformat()
    return v


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(to_jsonable(data), indent=2) + "\n", encoding="utf-8")


def write_xlsx(path: Path, sheets: dict[str, tuple[list[str], list[dict]]]) -> None:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    wb = Workbook()
    wb.remove(wb.active)
    for name, (columns, rows) in sheets.items():
        ws = wb.create_sheet(name[:31])
        ws.append(columns)
        for c in ws[1]:
            c.font = Font(bold=True)
        for r in rows:
            vals = []
            for c in columns:
                v = r.get(c)
                if isinstance(v, (list, tuple)):
                    v = ";".join(map(str, v))
                vals.append(safe_cell(v) if isinstance(v, str) else v)
            ws.append(vals)
        for i, c in enumerate(columns, start=1):
            ws.column_dimensions[ws.cell(1, i).column_letter].width = min(60, max(10, len(c) + 2))
        ws.freeze_panes = "A2"
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
