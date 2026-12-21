# Adjustments, approval and import

An **attendance adjustment** is a request to change one or more attendance days: a forgotten
clock-out, a day of training, a faulty device. It counts only once approved. It is applied on
top of the punches when the day is computed; **punches are never edited or deleted**.

```python
from fingerprint_attendance import services

adjustment = services.create_adjustment(
    enrollee, start_date="2026-07-06", adjustment_type="missed_clock_out",
    clock_out="17:30", reason="Forgot to clock out", by=request.user)      # pending, no effect

services.approve(adjustment, by=manager, note="Confirmed")   # recomputes the day
services.reject(adjustment, by=manager, note="...")
services.cancel(adjustment, by=request.user)                 # also undoes an approved one
```

`approve_adjustment`, `reject_adjustment` and `cancel_adjustment` are the same functions under
longer names.

| Status | Can become |
|---|---|
| `pending` | `approved`, `rejected`, `cancelled` |
| `approved` | `cancelled` (the day goes back to what the punches say) |
| `rejected`, `cancelled` | final |

## Types

| Type | Effect when no status or credit is given |
|---|---|
| `sick` | status `on_leave`, credit 1, counted as an absence |
| `official_duty`, `training`, `remote_work` | that status, credit 1 |
| `half_day` | status `half_day`, credit 0.5 |
| `device_fault`, `missed_clock_out`, `manual_correction`, `other` | none: give a time, a status or a credit |

Add your own:

```python
from fingerprint_attendance.registry import adjustment_types
adjustment_types.register("jury_service", "Jury service", status="on_leave", credit="1",
                          absence=True)
```

## How it is applied

- `credit` (0 to 1) is the credit of the **whole day**, not an addition.
- `clock_in` / `clock_out` replace what the punches say, and status, lateness and credit follow
  from the new times. A clock-out earlier than the clock-in is on the next day, so overnight
  shifts work.
- A request for several dates skips rest days and holidays. A request for one date always
  applies.
- Two pending or approved adjustments of one person cannot overlap.
- `evidence_ref` is a text or URL. The package stores no files.

## Who may decide

`APPROVAL_BACKEND` decides. The default checks the Django permissions
`approve_attendanceadjustment`, `reject_attendanceadjustment` and
`cancel_attendanceadjustment`; people may cancel their own pending request. **A person with the
approve permission may also approve their own request.** To forbid that, or to use your own
workflow:

```python
from fingerprint_attendance.approvals import PermissionApprovalBackend

class FourEyes(PermissionApprovalBackend):
    def submitted(self, adjustment):
        start_my_workflow(reference=str(adjustment.uuid))   # optional

    def can_approve(self, adjustment, by):
        return super().can_approve(adjustment, by) and adjustment.requested_by_id != by.pk
```

When your own workflow has already checked everything, call
`services.approve(adjustment, force=True)`. `submitted()` also runs for imported rows, so a
backend that approves there approves imports too; that choice is yours.

## Import from a spreadsheet

XLSX needs `pip install "django-fingerprint-attendance[xlsx]"`. CSV works without it.

1. **Template.** `GET attendance-imports/template/?kind=adjustments&output=xlsx`
   (`kind`: `adjustments` or `manual_punches`; `output`: `csv` or `xlsx`). The file carries its
   template version; do not remove the first line of the CSV.
2. **Upload.** `POST attendance-imports/` as multipart with `kind` and `file`. Nothing is
   created. The answer lists `accepted` rows and `rejected` rows with a reason per column.
3. **Correct.** `GET attendance-imports/{id}/errors/?output=csv` downloads the rejected rows in
   the template's layout with an extra `errors` column. Fix and upload that file.
4. **Commit.** `POST attendance-imports/{id}/commit/` creates one **pending** adjustment per
   accepted row: all of them, or none when something changed since the preview. `discard/`
   throws the preview away.

| Columns | |
|---|---|
| `adjustments` | `employee_code`, `date`, `end_date`, `adjustment_type`, `status`, `credit`, `clock_in`, `clock_out`, `paid`, `reason`, `reference`, `evidence_ref` |
| `manual_punches` | `employee_code`, `date`, `clock_in`, `clock_out`, `reason`, `reference`, `evidence_ref` |

`employee_code` is the value of `EMPLOYEE_LOOKUP_FIELD`. Dates are `YYYY-MM-DD`, times `HH:MM`.

Rejected with a reason: unknown employee, bad date or time, invalid type, status or credit,
a duplicate or overlap (with existing adjustments or within the file), and dates in a
[locked period](periods.md). The whole file is refused when its template version is missing or
outdated, the columns do not match, or it exceeds `IMPORT_MAX_ROWS` / `IMPORT_MAX_BYTES`.

Importing **never approves anything**. A `manual_punches` file creates pending
`manual_correction` adjustments, not punches. (`POST punches/import/` still stores real punches
directly, as in 0.1.0.)

In Python: `services.import_template`, `preview_import`, `import_errors`, `commit_import`,
`discard_import`.

## Events

`adjustment_created`, `adjustment_approved`, `adjustment_rejected`, and
`adjustment_status_changed` for every decision including cancelling. See [events](events.md).
