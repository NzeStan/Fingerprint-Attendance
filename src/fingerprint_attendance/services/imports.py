"""Spreadsheet import of adjustments and manual punches: template, preview, commit.

Nothing is created before ``commit_import()``, and what it creates is always ``pending``.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date
from typing import Any

from django.core.exceptions import ValidationError
from django.db import transaction

from .. import owners
from ..conf import get_employee_model, settings
from ..constants import AdjustmentSource, ImportKind, ImportStatus
from ..exceptions import FPAError, InvalidInput, NotAllowed
from ..locks import LockBook
from ..utils import tabular
from ..utils.timeutils import now
from .adjustments import ACTIVE_STATUSES, _user, create_adjustment, validate_values
from .audit import log_action

TEMPLATE_VERSION = "1"
MARKER = "#fpa-template"
ERRORS_COLUMN = "errors"
COLUMNS: dict[str, tuple[str, ...]] = {
    ImportKind.ADJUSTMENTS: (
        "employee_code", "date", "end_date", "adjustment_type", "status", "credit", "clock_in",
        "clock_out", "paid", "reason", "reference", "evidence_ref"),
    ImportKind.MANUAL_PUNCHES: (
        "employee_code", "date", "clock_in", "clock_out", "reason", "reference", "evidence_ref"),
}
REQUIRED: dict[str, set[str]] = {
    ImportKind.ADJUSTMENTS: {"employee_code", "date", "adjustment_type"},
    ImportKind.MANUAL_PUNCHES: {"employee_code", "date"},
}
#: model field -> spreadsheet column
_COLUMN_OF = {"start_date": "date", "proposed_status": "status", "is_paid": "paid"}
_BOOLEANS = {"yes": True, "y": True, "true": True, "1": True,
             "no": False, "n": False, "false": False, "0": False}


def _kind(kind: str) -> str:
    if kind not in COLUMNS:
        raise InvalidInput(f"kind must be one of {', '.join(COLUMNS)}", code="invalid_kind",
                           details={"kind": "invalid"})
    return str(kind)


def _render(kind: str, file_format: str, header: list[str],
            rows: list[list[Any]]) -> tuple[bytes, str]:
    marker = [MARKER, kind, TEMPLATE_VERSION]
    if file_format == "csv":
        return tabular.to_csv(header, rows, first_line=marker), tabular.CSV_TYPE
    if file_format == "xlsx":
        return tabular.to_xlsx(header, rows, sheet=kind, meta=marker,
                               text_rows=500), tabular.XLSX_TYPE
    raise InvalidInput("format must be csv or xlsx", code="invalid_format")


def import_template(kind: str, file_format: str = "csv") -> tuple[bytes, str]:
    """The empty file to fill in, as ``(content, content type)``."""
    kind = _kind(kind)
    return _render(kind, file_format, list(COLUMNS[kind]), [])


# --------------------------------------------------------------------------- preview


def _check_marker(marker: list[str], kind: str) -> None:
    if len(marker) < 3 or marker[0] != MARKER:
        raise InvalidInput("the file is not based on a downloaded template",
                           code="missing_template_version")
    if marker[1] != kind:
        raise InvalidInput(f"this is a template for {marker[1]}, not {kind}",
                           code="wrong_template")
    if marker[2] != TEMPLATE_VERSION:
        raise InvalidInput(f"template version {marker[2]} is outdated; download version "
                           f"{TEMPLATE_VERSION}", code="outdated_template")


def _check_header(cells: list[str], kind: str) -> list[str]:
    header = [c.strip().lower() for c in cells]
    while header and not header[-1]:
        header.pop()
    unknown = [c or "(blank)" for c in header if c not in COLUMNS[kind] and c != ERRORS_COLUMN]
    missing = sorted(REQUIRED[kind] - set(header))
    repeated = sorted({c for c in header if header.count(c) > 1})
    if unknown or missing or repeated:
        raise InvalidInput("the column headings do not match the template", code="bad_columns",
                           details={"unknown": unknown, "missing": missing,
                                    "repeated": repeated})
    return header


def _people(codes: Iterable[str], owner_key: Any) -> dict[str, list[Any]]:
    """Enrollees by employee code (``EMPLOYEE_LOOKUP_FIELD``), within one owner."""
    from ..models import Enrollee
    from .summaries import employee_code

    field = settings.EMPLOYEE_LOOKUP_FIELD
    model_field: Any = get_employee_model()._meta.pk if field == "pk" else None
    if model_field is None and "__" not in field:
        model_field = get_employee_model()._meta.get_field(field)
    values = []
    for code in codes:
        try:
            values.append(model_field.to_python(code) if model_field is not None else code)
        except ValidationError:
            continue
    found: dict[str, list[Any]] = {}
    for start in range(0, len(values), 500):
        rows = Enrollee.objects.select_related("employee").filter(
            **{f"employee__{field}__in": values[start:start + 500]})
        for enrollee in owners.scope(rows, owner_key):
            found.setdefault(employee_code(enrollee.employee), []).append(enrollee)
    return found


class _Validator:
    """Validates rows against the database and against each other."""

    def __init__(self, kind: str, owner_key: Any, rows: list[tuple[int, dict[str, str]]]) -> None:
        from ..models import AttendanceAdjustment

        self.kind = kind
        self.people = _people({r["employee_code"] for _, r in rows if r.get("employee_code")},
                              owner_key)
        self.locks = LockBook()
        self.taken: dict[Any, list[tuple[date, date, str]]] = {}
        ids = [p.pk for people in self.people.values() for p in people]
        for start in range(0, len(ids), 500):
            for adjustment in AttendanceAdjustment.objects.filter(
                    enrollee__in=ids[start:start + 500], status__in=ACTIVE_STATUSES):
                self.taken.setdefault(adjustment.enrollee_id, []).append(
                    (adjustment.start_date, adjustment.end_date,
                     f"an existing {adjustment.status} adjustment"))

    def check(self, number: int, row: dict[str, str]) -> tuple[dict[str, Any] | None,
                                                               list[dict[str, str]]]:
        errors: list[dict[str, str]] = []

        def bad(column: str, code: str, message: str) -> None:
            errors.append({"column": column, "code": code, "message": message})

        code = row.get("employee_code", "")
        people = self.people.get(code, [])
        if not code:
            bad("employee_code", "required", "an employee code is required")
        elif not people:
            bad("employee_code", "unknown_employee", f"no enrolled employee has code {code!r}")
        elif len(people) > 1:
            bad("employee_code", "ambiguous_employee", f"several employees have code {code!r}")

        paid: Any = row.get("paid") or None
        if paid is not None:
            paid = _BOOLEANS.get(paid.strip().lower(), paid)
        punches = self.kind == ImportKind.MANUAL_PUNCHES
        clean, problems = validate_values({
            "start_date": row.get("date"), "end_date": row.get("end_date"),
            "adjustment_type": "manual_correction" if punches else
            row.get("adjustment_type", "").strip().lower(),
            "proposed_status": row.get("status", "").strip().lower(),
            "credit": row.get("credit"), "clock_in": row.get("clock_in"),
            "clock_out": row.get("clock_out"), "is_paid": paid, "reason": row.get("reason"),
            "reference": row.get("reference"), "evidence_ref": row.get("evidence_ref")})
        for problem in problems:
            if punches and problem.field == "adjustment_type":
                bad("clock_in", "required", "a clock-in or clock-out time is required")
            else:
                bad(_COLUMN_OF.get(problem.field, problem.field), problem.code, problem.message)
        start, end = clean["start_date"], clean["end_date"]
        if not errors:
            enrollee = people[0]
            if self.locks.locked_dates(enrollee.owner_key, start, end):
                bad("date", "period_locked", "the date is in a locked period")
            for low, high, what in self.taken.get(enrollee.pk, []):
                if start <= high and end >= low:
                    same = (start, end) == (low, high)
                    bad("date", "duplicate" if same else "overlap",
                        f"{'same dates as' if same else 'overlaps'} {what}")
                    break
        if errors:
            return None, errors
        self.taken.setdefault(enrollee.pk, []).append((start, end, f"row {number}"))
        values = {k: (v if isinstance(v, (str, bool, type(None))) else str(v))
                  for k, v in clean.items()}
        return {"row": number, "enrollee": str(enrollee.uuid), "employee_code": code,
                "display_name": enrollee.display_name, **values}, []


def preview_import(kind: str, data: bytes, *, filename: str = "", owner_key: str | None = None,
                   by: Any = None) -> Any:
    """Validate an uploaded file and store the outcome. Problems with the file as a whole raise
    ``InvalidInput``; problems in rows are listed in ``rejected``."""
    from ..models import AttendanceImport

    kind = _kind(kind)
    owner_key = owners.required_owner(owner_key)
    if len(data) > settings.IMPORT_MAX_BYTES:
        raise InvalidInput(f"the file is larger than {settings.IMPORT_MAX_BYTES} bytes",
                           code="file_too_large")
    file_format, marker, table = tabular.read_table(data, max_rows=settings.IMPORT_MAX_ROWS)
    _check_marker(marker, kind)
    if not table:
        raise InvalidInput("the file has no column headings", code="bad_columns")
    header = _check_header(table[0][1], kind)
    rows = [(number, {name: (cells[i] if i < len(cells) else "")
                      for i, name in enumerate(header) if name != ERRORS_COLUMN})
            for number, cells in table[1:]]
    rows = [(number, row) for number, row in rows if any(row.values())]
    if not rows:
        raise InvalidInput("the file has no rows", code="empty_file")
    scope = owner_key if owners.enabled() else owners.ALL_OWNERS
    validator = _Validator(kind, scope, rows)
    accepted, rejected = [], []
    for number, row in rows:
        clean, errors = validator.check(number, row)
        if clean is not None:
            accepted.append(clean)
        else:
            rejected.append({"row": number, "values": row, "errors": errors})
    batch = AttendanceImport.objects.create(
        kind=kind, filename=filename[:255], file_format=file_format, owner_key=owner_key,
        accepted=accepted, rejected=rejected, uploaded_by=_user(by))
    log_action("import.preview", actor=by, obj=batch,
               metadata={"accepted": len(accepted), "rejected": len(rejected)})
    return batch


def import_errors(batch: Any, file_format: str = "csv") -> tuple[bytes, str]:
    """Rejected rows with their reasons, in the template's layout: correct and upload again."""
    columns = COLUMNS[batch.kind]
    rows = [[item["values"].get(c, "") for c in columns]
            + ["; ".join(f"{e['column']}: {e['message']}" for e in item["errors"])]
            for item in batch.rejected]
    return _render(batch.kind, file_format, [*columns, ERRORS_COLUMN], rows)


# --------------------------------------------------------------------------- commit


def commit_import(batch: Any, *, by: Any = None) -> list[Any]:
    """Create pending adjustments for the accepted rows: all of them, or none when something
    changed since the preview. A file can be committed once."""
    from ..models import AttendanceImport, Enrollee

    with transaction.atomic():
        current = AttendanceImport.objects.select_for_update().get(pk=batch.pk)
        if current.status != ImportStatus.PREVIEW:
            raise NotAllowed(f"the import is already {current.status}", code="invalid_transition")
        if not current.accepted:
            raise NotAllowed("the import has no accepted rows", code="nothing_to_import")
        wanted = {row["enrollee"] for row in current.accepted}
        people: dict[str, Any] = {}
        scope = current.owner_key if owners.enabled() else owners.ALL_OWNERS
        ordered = sorted(wanted)
        for start in range(0, len(ordered), 500):
            found = Enrollee.objects.filter(uuid__in=ordered[start:start + 500])
            people.update({str(e.uuid): e for e in owners.scope(found, scope)})
        created, problems = [], []
        locks = LockBook()
        for row in current.accepted:
            values = {k: v for k, v in row.items()
                      if k not in ("row", "enrollee", "employee_code", "display_name")}
            enrollee = people.get(row["enrollee"])
            try:
                if enrollee is None:
                    raise InvalidInput("the employee is no longer enrolled",
                                       code="unknown_employee")
                created.append(create_adjustment(
                    enrollee, **values, source=AdjustmentSource.IMPORT, by=by,
                    import_batch=current, _locks=locks))
            except FPAError as exc:
                problems.append({"row": row["row"], "code": exc.code, "message": exc.message})
        if problems:
            raise NotAllowed("some rows are no longer valid; upload the file again",
                             code="import_outdated", details={"rows": problems[:200]})
        current.status = ImportStatus.COMMITTED
        current.committed_by, current.committed_at = _user(by), now()
        current.save(update_fields=["status", "committed_by", "committed_at", "updated_at"])
        log_action("import.commit", actor=by, obj=current, metadata={"created": len(created)})
    for field in ("status", "committed_by", "committed_at"):
        setattr(batch, field, getattr(current, field))
    return created


def discard_import(batch: Any, *, by: Any = None) -> Any:
    with transaction.atomic():
        current = type(batch).objects.select_for_update().get(pk=batch.pk)
        if current.status != ImportStatus.PREVIEW:
            raise NotAllowed(f"the import is already {current.status}", code="invalid_transition")
        current.status = ImportStatus.DISCARDED
        current.accepted, current.rejected = [], []
        current.save()
        log_action("import.discard", actor=by, obj=current)
    return current
