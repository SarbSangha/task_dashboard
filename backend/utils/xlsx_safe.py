"""Spreadsheet formula injection guard for XLSX exports (SEC-031).

User / captured text that starts with =, +, -, @, tab or CR is treated as a
formula by Excel / Sheets when the export is opened (e.g. =HYPERLINK(...) or
DDE payloads). Prefixing a single quote makes it plain text - the same rule
services/sheet_activity_service._csv_safe already applies to CSV.
Numbers, dates and None pass through unchanged.
"""

_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def install_illegal_character_guard() -> None:
    """Round 11 (SEC-R11-B5-01 / SEC-R11-B5-05): openpyxl refuses text holding XML-illegal
    control characters (x00-x08, x0b, x0c, x0e-x1f) with IllegalCharacterError, so one task
    title / prompt / comment containing such a character (pasted from a PDF, a terminal...)
    made the whole export answer 500 - only two of the exporters stripped them. This makes
    openpyxl's own per-cell string check drop those characters instead, for every workbook
    built anywhere in the app (normal and write-only cells). Idempotent."""
    from openpyxl.cell import cell as _cell_module
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE

    original = _cell_module.Cell.check_string
    if getattr(original, "_rmw_strips_illegal", False):
        return

    def check_string(self, value):
        if isinstance(value, str):
            value = ILLEGAL_CHARACTERS_RE.sub("", value)
        return original(self, value)

    check_string._rmw_strips_illegal = True
    _cell_module.Cell.check_string = check_string


install_illegal_character_guard()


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
