# Summary and period locks

## Summary

Totals per person for a date range, ready to hand to whatever comes after attendance:

```python
from fingerprint_attendance import services

rows = services.summary([employee_1, employee_2], date(2026, 7, 1), date(2026, 7, 31))
rows = services.summary(None, start, end)          # everyone
services.summary_csv(rows); services.summary_xlsx(rows)   # bytes
```

`GET attendance-summary/?from=2026-07-01&to=2026-07-31&output=json` (or `csv`, `xlsx`), with
optional `enrollee=` and `group=`. It needs the `view_attendanceday` permission.

| Value | Meaning |
|---|---|
| `scheduled_days` | working days, including days of approved absence |
| `present_days` | days with any attendance |
| `total_credit` | sum of daily credit |
| `paid_absences` | per type: `days` and `credit` |
| `unpaid_absences` | in days, half days count as 0.50; includes unexplained absence |
| `absent_days`, `incomplete_days`, `paid_holidays` | day counts |
| `worked_minutes` | total |
| `overtime_minutes` | `normal`, `rest_day`, `public_holiday` |
| `late_count`, `late_minutes`, `early_leave_minutes` | totals |
| `missing_days` | working days that have not been computed yet. **It should be 0 before you use the totals**; run `fpa_generate_absences --date` for each such day. |
| `locked` | whether every date in the range is locked |

Credits are `Decimal` in Python and strings in JSON. CSV and XLSX output protects against
formula injection.

## Locking a period

Lock a period once its results have been used, so that they cannot change afterwards:

```python
period = services.lock_period(date(2026, 7, 1), date(2026, 7, 31), name="July 2026",
                              by=request.user)
services.unlock_period(period, by=request.user, note="Correction", recompute=True)
services.relock_period(period, by=request.user)
```

or `POST attendance-periods/` (creating locks) and `attendance-periods/{id}/unlock/`
(`{"note": "...", "recompute": true}`) / `lock/`. These need the `lock_attendanceperiod` and
`unlock_attendanceperiod` permissions.

While dates are locked:

- attendance days do not change, whatever triggers it: recompute, new holidays or schedules,
  a new policy, custom processors, or saving the model directly (a raw
  `QuerySet.update()` is not caught);
- creating or approving an adjustment for them, or cancelling an approved one, is refused with
  `period_locked` (409). A pending one can still be rejected or cancelled, because that changes
  nothing;
- late punches are still **stored**, with the `locked_period` flag. Nothing is lost: unlock
  with `recompute=True` to take them in.

Find late arrivals with `Punch.objects.with_flag("locked_period")`.

With [several owners](owners.md), each owner has its own locks. Locked periods may not overlap.
Locking does not check pending adjustments or `missing_days`; look at them first.

`period_locked` and `period_unlocked` are sent as signals, webhooks and realtime events.
