"""Spreadsheet formula injection guard for XLSX exports (SEC-031).

User / captured text that starts with =, +, -, @, tab or CR is treated as a
formula by Excel / Sheets when the export is opened (e.g. =HYPERLINK(...) or
DDE payloads). Prefixing a single quote makes it plain text - the same rule
services/sheet_activity_service._csv_safe already applies to CSV.
Numbers, dates and None pass through unchanged.
"""

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def xlsx_safe(value):
    if isinstance(value, str) and value[:1] in _FORMULA_PREFIXES:
        return "'" + value
    return value


def xlsx_safe_row(values):
    return [xlsx_safe(v) for v in values]


def neutralize_formulas(wb):
    """SEC-031 (round 7): call right before saving a workbook that has NO
    intended formulas. openpyxl stores any string starting with '=' as a
    formula, so a task title / prompt / name such as =HYPERLINK(...) became a
    live formula. In .xlsx only formula cells are dangerous (+, -, @ text stays
    text), so turning every formula cell back into a string keeps the exact
    text and covers every column, present and future. Returns the count."""
    changed = 0
    for ws in getattr(wb, "worksheets", []):
        try:
            rows = ws.iter_rows()
        except Exception:  # noqa: BLE001 - write-only sheets can't be read back
            continue
        for row in rows:
            for cell in row:
                if getattr(cell, "data_type", None) == "f":
                    cell.data_type = "s"
                    changed += 1
    return changed
