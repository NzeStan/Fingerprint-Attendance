# Policies, credit and overtime

Every attendance day stores a `credit` (a `Decimal`, `1.00` = a full day), whole minutes worked,
late, left early and in overtime, what the result came from, and the policy version used. The
package stops there: turning credit into money is up to you.

| Field of `AttendanceDay` | Meaning |
|---|---|
| `credit` | total credit for the day, including paid absence |
| `worked_minutes`, `late_minutes`, `early_leave_minutes` | after rounding, grace and breaks |
| `overtime_minutes`, `overtime_rest_day_minutes`, `overtime_holiday_minutes` | overtime by kind of day |
| `origin` | `punch`, `adjustment`, `absence`, or empty when nothing explains the day |
| `absence_type`, `absence_credit`, `absence_reference` | the approved absence, if any |
| `policy`, `policy_version` | the policy version that produced the result |

## Without a policy

Results are those of 0.1.0. Credit is 1 for a day worked and 0 for `absent`, `incomplete` and
days off. Approved absences bring their own credit. Overtime is 0.

## Create a policy

```python
from fingerprint_attendance import services

services.create_policy(
    "Office staff", effective_from=date(2026, 7, 1),
    grace_in_minutes=10,
    round_in_minutes=15, round_in_mode="nearest",      # nearest, up or down
    round_out_minutes=15, round_out_mode="down",
    unpaid_break_minutes=60, break_after_minutes=300,  # deduct only after 5 hours
    credit_rules=[
        {"credit": "1.0", "in_before": "09:30", "min_worked_minutes": 420},
        {"credit": "0.5", "min_worked_minutes": 240},
    ],
    overtime_after_minutes=30,
)
```

or `POST attendance-policies/` with the same fields, or the admin.

- **Credit rules**: the first match wins; no match is 0. `in_before` is the local clock time
  after rounding. An empty list gives the default credit.
- **Breaks**: `unpaid_break_minutes` is deducted (empty keeps the shift's break).
  `paid_break_minutes` is only recorded.
- **Overtime** on a working day is the time beyond the shift, or beyond `standard_minutes`
  when there is no shift. On rest days and public holidays all worked time is overtime. Less
  than `overtime_after_minutes` counts as none.
- **Work on days off** earns overtime but no credit, unless `credit_non_working_days` is set.

## Versions

A policy is never edited. Creating another one for the same scope and target adds the next
version with its own `effective_from`; each day uses the version in force on that date. Creating
a version recomputes the affected days up to 400 days back. Days in a
[locked period](periods.md) never change. A version that was used cannot be deleted.

## Who gets which policy

The most specific scope wins: **group, then shift, then global**.

| `scope` | `target` |
|---|---|
| `global` | empty |
| `shift` | the shift's name, or the id of a `WorkSchedule` |
| `group` | a key of your choice, returned by `POLICY_GROUP_RESOLVER` |

```python
FINGERPRINT_ATTENDANCE["POLICY_GROUP_RESOLVER"] = "myapp.attendance.policy_group"

def policy_group(enrollee, work_date):
    return enrollee.employee.grade     # or None
```

## Custom rules

For anything the fields cannot express, register a callable under a name:

```python
FINGERPRINT_ATTENDANCE["POLICY_CUSTOM_RULES"] = {"double_shift": "myapp.attendance.double_shift"}

def double_shift(ctx, policy, credit):
    """ctx has work_date, first_in, last_out, worked, shift, day_info, statuses, enrollee."""
    return Decimal("2") if ctx.worked and ctx.worked >= timedelta(hours=14) else credit
```

A policy then names it: `custom_rule="double_shift"`. Policies hold the name and not the dotted
path, so somebody who may edit policies through the API cannot make the server import code of
their choice. `fpa.E025` reports a rule that cannot be imported.

## Time zones

By default all days are computed in one timezone (`ATTENDANCE_TIMEZONE`). To compute each
person's days in local time, set the timezone on their device group and:

```python
FINGERPRINT_ATTENDANCE["ATTENDANCE_ZONE_RESOLVER"] = "site"
```

The person's first device group (by name) with a timezone decides. Use a callable
`(enrollee, default) -> ZoneInfo | str | None` for other rules. It applies to day boundaries,
shift times, credit rules, adjustments and overnight shifts.

Devices have a timezone too, used to read the local times they send. A device without one uses
the timezone of its group, then `DEFAULT_DEVICE_TIMEZONE`.
