"""Streaming (write-only) XLSX helpers - round 10 (PERF-B3-01 / PERF-B5-11).

A normal openpyxl Workbook keeps every cell as a Python object (styles included):
a 50,000-row x 20-column export is about a million cells, hundreds of MB in the
worker, and the RMW data export could hold several such sheets at once. A
write-only workbook streams each sheet's rows to a temp file instead.

Write-only sheets can't be read back or edited after a row is written, so:

* the big data sheets are written row by row with ``cell(...)`` (style, number
  format, hyperlink and the SEC-031 formula guard applied per cell);
* the small layout sheets (summary, key figures, per-employee tables - a few
  hundred cells) are still built by the existing cell-by-cell code in a scratch
  normal workbook and then copied, styles and all, with ``copy_sheet_into``.
"""
from __future__ import annotations

import json
from copy import copy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Optional

from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell

import utils.xlsx_safe  # noqa: F401  round 11: installs the control-character guard


def stream_workbook() -> Workbook:
    return Workbook(write_only=True)


def discard(workbook: Workbook) -> None:
    """Delete the temp files of a write-only workbook that will not be saved (an
    export that failed half way). Saving removes them itself; without this they
    stayed in /tmp - with part of the exported data - until the worker exited."""
    for ws in list(getattr(workbook, "_sheets", [])):
        writer = getattr(ws, "_writer", None)
        if writer is None:
            continue
        # Close the row stream, then the file stream, then delete the file. Each step
        # is detached afterwards so garbage collection doesn't try to close them again
        # (that printed lxml "not in an element" noise at exit).
        for close in (getattr(getattr(ws, "_rows", None), "close", None), writer.close):
            try:
                if close:
                    close()
            except Exception:  # noqa: BLE001 - half-written stream; the file is removed below
                pass
        try:
            ws._rows = None
            writer.xf = None
        except Exception:  # noqa: BLE001
            pass
        try:
            writer.cleanup()
        except Exception:  # noqa: BLE001 - already gone
            pass
        ws._writer = None


_SCALARS = (str, int, float, bool, Decimal, datetime, date, time, timedelta)
_MAX_CELL_CHARS = 32000


def _scalar(value: Any) -> Any:
    """Round 11 (BUG-R11-B3-07s): a value openpyxl can't store (a list / dict from client
    metadata, e.g. klingAccountLabel = ["a"]) made the whole export a 500. Collections become
    JSON text, anything else non-scalar its text form."""
    if value is None or isinstance(value, _SCALARS):
        return value
    try:
        text = json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (dict, list, tuple, set)) else str(value)
    except (TypeError, ValueError):
        text = str(value)
    return text[:_MAX_CELL_CHARS]


def cell(ws, value: Any, *, font=None, fill=None, alignment=None, number_format: Optional[str] = None,
         hyperlink: Optional[str] = None, style: Optional[str] = None) -> WriteOnlyCell:
    """One styled write-only cell. A value openpyxl would store as a formula (text
    starting with '=') is stored as text - SEC-031, the per-cell form of
    utils.xlsx_safe.neutralize_formulas (which can't read a write-only sheet)."""
    c = WriteOnlyCell(ws, value=_scalar(value))
    if c.data_type == "f":
        c.data_type = "s"
    if style:
        c.style = style
    if font is not None:
        c.font = font
    if fill is not None:
        c.fill = fill
    if alignment is not None:
        c.alignment = alignment
    if number_format:
        c.number_format = number_format
    if hyperlink:
        c.hyperlink = hyperlink
    return c


def copy_sheet_into(src, dst) -> None:
    """Copy a (small) normal worksheet into an empty write-only sheet: values,
    styles, hyperlinks, column widths, row heights, freeze panes and filter.
    Formula-looking text is stored as text (SEC-031)."""
    for letter, dim in src.column_dimensions.items():
        if dim.width:
            dst.column_dimensions[letter].width = dim.width
    for index, dim in src.row_dimensions.items():
        if dim.height:
            dst.row_dimensions[index].height = dim.height
    if src.freeze_panes:
        dst.freeze_panes = src.freeze_panes
    if src.auto_filter and src.auto_filter.ref:
        dst.auto_filter.ref = src.auto_filter.ref
    for row in src.iter_rows(min_row=1, max_row=src.max_row, max_col=src.max_column):
        out = []
        for source in row:
            if source.value is None and not source.has_style:
                out.append(None)
                continue
            c = WriteOnlyCell(dst, value=source.value)
            if c.data_type == "f":
                c.data_type = "s"
            if source.has_style:
                c.font = copy(source.font)
                c.fill = copy(source.fill)
                c.border = copy(source.border)
                c.alignment = copy(source.alignment)
                c.number_format = source.number_format
                c.protection = copy(source.protection)
            if source.hyperlink is not None and source.hyperlink.target:
                c.hyperlink = source.hyperlink.target
            out.append(c)
        dst.append(out)
