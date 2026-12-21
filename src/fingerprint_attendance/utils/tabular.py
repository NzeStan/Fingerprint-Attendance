"""CSV and XLSX reading/writing. XLSX needs the ``[xlsx]`` extra (openpyxl)."""

from __future__ import annotations

import csv
import io
import zipfile
from collections.abc import Iterable, Sequence
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from ..exceptions import DependencyMissing, InvalidInput

CSV_TYPE = "text/csv; charset=utf-8"
XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
META_SHEET = "_fpa_meta"
MAX_UNPACKED = 100 * 1024 * 1024
MAX_COLUMNS = 60


def require_openpyxl() -> Any:
    try:
        import openpyxl
    except ImportError as exc:
        raise DependencyMissing("XLSX files need openpyxl: pip install "
                                "'django-fingerprint-attendance[xlsx]'") from exc
    return openpyxl


def _safe(value: Any) -> Any:
    """Neutralise text a spreadsheet would run as a formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def to_csv(header: Sequence[str], rows: Iterable[Sequence[Any]], *,
           first_line: Sequence[str] | None = None) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    if first_line:
        writer.writerow(first_line)
    writer.writerow(header)
    for row in rows:
        writer.writerow(["" if v is None else _safe(v) for v in row])
    return buffer.getvalue().encode("utf-8-sig")  # the BOM makes Excel read UTF-8


def to_xlsx(header: Sequence[str], rows: Iterable[Sequence[Any]], *, sheet: str = "Data",
            meta: Sequence[Any] | None = None, text_rows: int = 0) -> bytes:
    """``text_rows`` formats that many empty rows as text, so codes like ``007`` survive."""
    openpyxl = require_openpyxl()
    from openpyxl.styles import Font

    book = openpyxl.Workbook()
    page = book.active
    page.title = sheet
    page.append(list(header))
    for cell in page[1]:
        cell.font = Font(bold=True)
    for row in rows:
        page.append([float(v) if isinstance(v, Decimal) else _safe(v) for v in row])
    page.freeze_panes = "A2"
    for index, name in enumerate(header, start=1):
        page.column_dimensions[openpyxl.utils.get_column_letter(index)].width = \
            max(12, len(name) + 2)
    for row_number in range(page.max_row + 1, page.max_row + 1 + text_rows):
        for column in range(1, len(header) + 1):
            page.cell(row_number, column).number_format = "@"
    if meta:
        hidden = book.create_sheet(META_SHEET)
        hidden.append([str(m) for m in meta])
        hidden.sheet_state = "hidden"
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def cell_text(value: Any) -> str:
    """The text a person would have typed for a cell."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, datetime):
        return value.date().isoformat() if value.time() == time(0) else \
            value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat(timespec="seconds" if value.second else "minutes")
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    text = str(value).strip()
    # undo the protection _safe() adds, so that a downloaded report can be uploaded again
    return text[1:] if text[:1] == "'" and text[1:2] in ("=", "+", "-", "@") else text


def read_table(data: bytes, *, max_rows: int) -> tuple[str, list[str], list[tuple[int, list[str]]]]:
    """Parse an uploaded file: ``(format, marker cells, [(row number, cells), ...])``.

    The marker is the first CSV line when it starts with ``#``, or the hidden sheet of an
    XLSX. Blank rows are skipped; the first returned row is the header.
    """
    if data[:4] == b"PK\x03\x04":
        marker, rows = _read_xlsx(data, max_rows)
        return "xlsx", marker, rows
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise InvalidInput("old .xls files are not supported; save as .xlsx or .csv",
                           code="unsupported_file")
    marker, rows = _read_csv(data, max_rows)
    return "csv", marker, rows


def _collect(source: Iterable[tuple[int, Sequence[Any]]],
             max_rows: int) -> list[tuple[int, list[str]]]:
    rows: list[tuple[int, list[str]]] = []
    for number, raw in source:
        if number > max_rows * 4 + 1000:
            raise InvalidInput(f"the file has too many rows (limit {max_rows})",
                               code="too_many_rows")
        cells = [cell_text(v) for v in raw[:MAX_COLUMNS]]
        if any(cells):
            rows.append((number, cells))
        if len(rows) > max_rows + 1:  # +1 for the header
            raise InvalidInput(f"the file has more than {max_rows} rows", code="too_many_rows")
    return rows


def _read_csv(data: bytes, max_rows: int) -> tuple[list[str], list[tuple[int, list[str]]]]:
    if b"\x00" in data:
        raise InvalidInput("not a CSV or XLSX file", code="unsupported_file")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")  # "CSV" saved by Excel on Windows
    first = text.split("\n", 1)[0]
    delimiter = max(",;\t", key=first.count)
    marker: list[str] = []
    try:
        reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter)
        numbered: list[tuple[int, Sequence[Any]]] = []
        for row in reader:
            if not marker and not numbered and row and row[0].startswith("#"):
                marker = [c.strip() for c in row if c.strip()]
                continue
            numbered.append((reader.line_num, row))
    except csv.Error as exc:
        raise InvalidInput(f"the CSV file cannot be read: {exc}", code="unsupported_file") from exc
    return marker, _collect(numbered, max_rows)


def _read_xlsx(data: bytes, max_rows: int) -> tuple[list[str], list[tuple[int, list[str]]]]:
    openpyxl = require_openpyxl()
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if sum(i.file_size for i in archive.infolist()) > MAX_UNPACKED:
                raise InvalidInput("the file is too large when unpacked", code="file_too_large")
        book = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except InvalidInput:
        raise
    except Exception as exc:  # openpyxl raises many types for damaged files
        raise InvalidInput("the XLSX file cannot be read", code="unsupported_file") from exc
    try:
        marker: list[str] = []
        if META_SHEET in book.sheetnames:
            for row in book[META_SHEET].iter_rows(max_row=1, max_col=5, values_only=True):
                marker = [cell_text(v) for v in row if v is not None]
        pages = [s for s in book.sheetnames if s != META_SHEET]
        if not pages:
            raise InvalidInput("the workbook has no data sheet", code="unsupported_file")
        rows = book[pages[0]].iter_rows(max_col=MAX_COLUMNS, values_only=True)
        return marker, _collect(enumerate(rows, start=1), max_rows)
    finally:
        book.close()
