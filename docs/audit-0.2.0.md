# Audit for 0.2.0

What 0.1.0 already does for each item planned for 0.2.0, where it lives, and what will change.
This is a plan: no package code has been changed yet.

- **Audited:** commit `c11c4c7`, `src/`, `tests/`, the guides and the example project.
- **Baseline:** 308 tests pass (Python 3.14, Django 6.1, SQLite). Ruff, mypy, coverage and
  PostgreSQL were not run for this audit.
- **"Probed"** means a throwaway test was run against 0.1.0 and the result observed.
- Paths are relative to `src/fingerprint_attendance/`.

## Result at a glance

| # | Item | In 0.1.0 | Main work |
|---|---|---|---|
| 1 | Owner scoping | Not at all | Owner key on records, scoping in every lookup, device sync kept inside one owner |
| 2 | Adjustments with approval | Partly: corrections to single punches, applied at once | New day-level adjustment with approval |
| 3 | Bulk import | Partly: punches as JSON, no preview | Templates, upload, preview, error report, commit |
| 4 | Absence provider | Partly: `LEAVE_PROVIDER` | Add credit and reference; feed both settings through one path |
| 5 | Policies and credits | Partly: grace and break on schedules | Versioned policy, credit, rounding, overtime split |
| 6 | Summary and locking | Not at all | Summary service, period lock, guards on every recompute path |
| 7 | Events | Partly: full delivery path, `attendance_computed` | Six new events, owner key in payloads |
| 8 | Time zones | Partly: per device, for reading punches only | Compute days in the site's zone |

## Decisions needed

Each has a recommendation that will be used unless you choose otherwise.

| # | Question | Recommendation |
|---|---|---|
| D1 | Are device PINs unique across the whole platform or per owner? | **Per owner.** Companies arrive with terminals that already use PINs 1, 2, 3. Today the second company could not register PIN 1, and the "already in use" error would reveal that someone else has it. The same applies to schedule and group names. With no resolver set, uniqueness stays global. |
| D2 | What does committing a **manual punch** file create? Punches have no pending state, so creating them directly would take effect at once. | **Pending `manual correction` adjustments**, so that importing never approves anything. The existing JSON endpoint `punches/import` keeps creating punches directly. |
| D3 | A person rostered Monday and Tuesday only is marked `absent` on Wednesday, and a person rostered on Saturday who does not come is marked `off` (both probed). Should the roster decide working days? | **Yes, through a new setting that is off by default**, so 0.1.0 results do not change. Turn it on for your platform, otherwise unpaid absences will be wrong for rostered staff. |
| D4 | When a person matches several policies, which wins? | **Group, then shift, then global.** |
| D5 | What credit applies when no policy is configured? | **1** for a day worked, **0** for `absent`, `incomplete` and days off. Leave uses the provider's credit. Overtime stays 0 without a policy. |
| D6 | Is "day recomputed" a new event? | **No. Reuse `attendance_computed`**, which already fires on every computation. A second name would be a duplicate. |
| D7 | Should owner keys also go on models not in your list? | **Yes:** device groups, holidays, shift assignments, webhook endpoints, enrollment agents, retired PINs, audit and device event logs, periods and import batches. Without them one owner's holidays, webhooks or logs reach another. |
| D8 | Should local-day computation be on by default? | **No, opt-in.** Projects with device time zones set today would otherwise see past days move. |

## 1. Owner scoping

**Status: not at all.** There is no owner concept anywhere in the package.

### Where owners would mix today

| Area | Where | Effect |
|---|---|---|
| **Fingerprint sync** | `sync/strategies.py:37` | The default strategy sends every person's templates to every active device. Probed: a template was queued to both `COMPANY-A` and `COMPANY-B`. |
| **Deletion** | `sync/engine.py:246` | Deleting a person queues "delete PIN 7" on every active device, which would remove another company's PIN 7. Probed. |
| **Punch matching** | `ingestion/pipeline.py:88` | People are matched by PIN alone, so a punch on one company's device is credited to another company's employee. Probed. |
| Other PIN lookups | `services/templates.py:156`, `services/enrollees.py:190`, `adms/views.py:174`, `pull/service.py:112`, `pins.py:59`, `api/serializers.py:510` | Same cause: templates, unknown punches, device users, pull sync, PIN checks and agent sessions |
| API reads | every `get_queryset` in `api/views.py`, plus health, calendar, `punches/latest` and the actions on devices | Lists and reports cover everyone |
| API writes | 17 `objects.all()` lookups in `api/serializers.py` | A caller could attach another owner's records by id |
| Webhooks | `webhooks/delivery.py:67` | Every event goes to every active endpoint |
| Realtime | `realtime/backends.py:15`, `realtime/consumers.py:20` | The `fpa.all` group gets everything, and a client may subscribe to any group |
| Jobs and calendar | `services/attendance.py`, `calendar/holidays.py:69`, `receivers.py:74` | Recompute, absence generation and holidays cover everyone |
| Admin | `admin.py` | Lists show every owner |

### What will change

- **Setting `OWNER_RESOLVER`** (dotted path, default `None`): a class with one method each for a
  device serial number, an enrollee and a request. The returned string is opaque to the package.
- **`owner_key`**: indexed, nullable, set when a record is created. Punches copy it from the
  device, adjustments and days from the enrollee.
- **One scoping helper** used by services, API, admin, exports, jobs and realtime. In the API it
  goes in the shared viewset mixin, so host apps that override a viewset are covered too.
  Related-record fields are scoped the same way.
- **Fail closed.** A request that resolves to no owner sees nothing. Platform administrators need
  an explicit "all owners" value from the resolver.
- **Sync guard outside the strategies**, so custom strategies cannot send a template to a device
  of another owner.
- **Unknown devices stay pending** when their serial number resolves to no owner, even if
  `ADMS_REQUIRE_DEVICE_APPROVAL` is off.
- **Command to fill in `owner_key`** on existing rows after the resolver is turned on, and a
  system check that warns while rows are missing it.

!!! warning "Limits of per-owner PINs (D1)"
    The rule uses conditional unique constraints. PostgreSQL and SQLite enforce them; MySQL does
    not, so there only the service-level check protects PINs. Reversing the migration is
    possible only while no PIN is used by two owners; it will stop with a clear message otherwise.

## 2. Attendance adjustments with approval

**Status: partly.**

**Exists:** `PunchAdjustment` (`models/abstract.py:541`) voids a punch or changes its state or
time. It is created by `services.adjust_punch` (`services/punches.py:75`) and
`POST punches/{id}/adjust/`. Saved punches cannot be edited.

**Missing:** anything about a whole day: date range, type, credit, paid flag, evidence, status,
approval. Current corrections take effect at once.

**What will change**

- Keep `PunchAdjustment` as the low-level correction tool. Add `AttendanceAdjustment` with the
  fields you listed. Its types live in a registry, like today's statuses, so host apps can add
  their own.
- It links to the **enrollee**, as punches and days do. An employee therefore needs an enrollee
  record, but not a fingerprint.
- Services `create_adjustment`, `approve`, `reject` and `cancel`, with one permission each.
  `APPROVAL_BACKEND` decides who may act and can hand the decision to the host's own workflow.
- Only these moves are allowed: pending to approved, rejected or cancelled, and approved to
  cancelled. Rows are locked during a decision so it cannot be made twice.
- The processor applies approved adjustments on top of the punches. It must also create a day
  where there are no punches, which it skips today.
- Endpoints, admin, audit log entries and the `adjustment_status_changed` signal.

**Defects to fix along the way**

- Moving a punch by several days loses it. Probed: moved by four days, the old day became
  `absent` and the new day was not created.
- With `PROCESS_ON_INGEST=False`, voiding a punch does not update the day. Probed. Decisions on
  adjustments will always recompute, whatever that setting says.

## 3. Bulk import

**Status: partly, for punches only.**

**Exists:** `services.import_punches` (`services/punches.py:36`) and `POST punches/import/`. They
take JSON rows, report rejected rows and save immediately.

**Missing:** files, templates, versions, preview, error report, and any import of adjustments.

**What will change**

- Keep the JSON endpoint unchanged.
- New flow: download a template, upload, preview, commit. An import batch stores the parsed rows,
  so commit works on what was previewed. Commit **validates again**, since a period may have been
  locked in between, and a batch can be committed only once.
- Every check you listed, reported with row number, column and reason. Overlaps are checked
  against other rows in the file as well as the database. `employee_code` uses the existing
  `EMPLOYEE_LOOKUP_FIELD` and finds only the caller's own people.
- The template version is in a header line in CSV and a hidden sheet in XLSX.
- File size and row limits. Text in generated files that starts like a formula is neutralised, so
  opening an error report cannot run one.
- `openpyxl` as the `[xlsx]` extra. Without it, CSV works and XLSX returns a clear error.

## 4. Absence provider

**Status: partly.**

**Exists:** `LEAVE_PROVIDER` (`calendar/providers.py:41`). It returns a date, type, label and
paid flag, and the `on_leave` rule already prevents an `absent` status.

**Missing:** credit, reference, part days, and the `get_absences(employee, start, end)` form.

**What will change**

- Add `ABSENCE_PROVIDER` with the form you described. The default returns nothing.
- Keep `LEAVE_PROVIDER` working. Both are converted to one internal type and read in one place,
  so there is no second system. If both cover a date, `ABSENCE_PROVIDER` wins.
- Order of effect on a day: approved adjustment, then absence, then punches. A half-day absence
  plus a half day worked adds up, to a maximum of 1.
- The host calls the existing `services.calendar_changed` when leave is approved later.

## 5. Policies and credits

**Status: partly.**

**Exists:** grace minutes and break minutes on `WorkSchedule` (`models/abstract.py:627`) and
`DEFAULT_SCHEDULE`. `AttendanceDay` (`models/abstract.py:565`) has status, worked duration, paid
flag and processor version. Late and early time exist only as seconds inside the `extra` JSON.
Overtime exists only in the example project.

**Missing:** a policy model, effective dates, rounding, paid and unpaid breaks, credit, overtime
split, origin and policy version.

**What will change**

- Add `AttendancePolicy` with `effective_from`, assigned globally, to a shift, or to a group key
  from a host-supplied resolver. Changing a policy means adding a version. A version that has
  been used cannot be edited, so every day can be traced to its rules.
- Credit rules are an ordered list ("in before X and worked at least Y gives 1.0"), or a dotted
  path for custom logic. Credits use `Decimal` throughout.
- Grace and breaks on schedules stay as the fallback, so existing setups keep their results.
- New `AttendanceDay` columns: credit, worked, late and early-leave minutes, three overtime
  columns, origin and policy version. `worked_duration` and the `extra` keys remain. Days
  computed before the upgrade have empty values until they are recomputed.
- Overtime: on a normal day, time beyond the scheduled hours, with an optional minimum. On rest
  days and public holidays, all time worked.

Custom processors that override `process_day` keep working, but fill the new columns only if they
call the shared helpers.

## 6. Period summary and locking

**Status: not at all.**

**What will change: summary**

- `services.summary(...)` and an endpoint returning JSON, CSV or XLSX. It reads stored days and
  does not recompute them, and it reports dates that have no stored day instead of guessing.
- "Scheduled days" means days with an expected shift, or working days when no schedule is in use
  (see D3).

**What will change: locking**

- `AttendancePeriod`: date range, owner and lock state, with `lock_period` and `unlock_period`
  services that need their own permissions. Periods of one owner may not overlap.
- Guards on every path that changes days: ingestion, `process_punch`, `process_range`,
  `recompute` (API, command and service), holiday, shift and schedule changes, absence
  generation, punch corrections, linking of unknown punches, and adjustments. They sit around the
  processor, so custom processors are covered.
- Late punches are stored with a `locked_period` flag. The flag must be set before saving because
  punches cannot be edited afterwards.
- Unlocking does not recompute by itself; it accepts an option to do so.

**Existing behaviour that matters here**

- Adding a holiday for a past date rewrites that day at once. Probed. Locks will stop this.
- If old punches were purged by `RETENTION_PUNCHES_DAYS`, recomputing turns a `present` day into
  `absent`. Probed. Recompute will skip days whose punches have been purged.
- Deleting an enrollee deletes their attendance days. Probed. The service will refuse this if any
  day is in a locked period, and suggest deactivating instead. Deleting the employee record
  directly in the host app still removes them, which the docs will state.
- Recomputing one person for 31 days took 189 queries in a probe with database schedules. Lookups
  will be loaded per range instead of per day, so large companies stay practical.

## 7. Events

**Status: partly.**

**Exists:** one call, `events.emit` (`events.py:49`), reaches signals, hooks, webhooks and
realtime. `attendance_computed` already reports each computed day.

**What will change**

- New events: `adjustment_created`, `adjustment_approved`, `adjustment_rejected`,
  `adjustment_status_changed`, `period_locked` and `period_unlocked`.
- `attendance_computed` gains credit, minutes, origin and policy version (D6).
- `owner_key` is always in the new events. It is added to existing events only when a resolver is
  set, because unset must mean unchanged payloads.
- Webhook endpoints receive only their owner's events. Realtime gets one group per owner, and
  subscriptions are checked.

Webhook endpoints with an empty event list mean "everything", so they will start receiving the
new events. The changelog will say so.

## 8. Time zones

**Status: partly.**

**Exists:** `Device.timezone` is used to convert punches to UTC. Overnight shifts work with
`DAY_BOUNDARY_RESOLVER="shift_aware"`, which is not the default.

**Missing:** days are computed in one zone for the whole installation
(`processing/boundaries.py:17`). Probed: with a Lagos installation, a New York shift from 11:00 to
19:00 is split into two `incomplete` days.

**What will change**

- Add `timezone` to `DeviceGroup`, which acts as the site. A device without its own zone uses its
  group's.
- Add an opt-in zone resolver for days. The built-in one uses the zone of the person's site, then
  the global zone. It uses the person and not the punch, because a day without punches needs a
  zone too, and someone who visits two sites still needs one zone per day.
- Absence generation applies its cut-off in each person's zone, so "yesterday" is right
  everywhere.
- Both day boundaries and shift times use that zone, so overnight shifts keep working.

## Compatibility and delivery

- **Migrations:** one new set of additive, reversible migrations after `0001_initial`. New columns
  are nullable. Reversing drops the new columns and tables, and with them any data entered there.
- **Settings:** every new one defaults to 0.1.0 behaviour, apart from the defect fixes named in
  sections 2 and 6.
- **Quality gates:** ruff, strict mypy, 90% coverage, the job without extras, and PostgreSQL in CI.
  Tests cover every case in your brief, with owner isolation checked on each route in section 1.
- **Docs:** README, guides, configuration reference, checks, changelog and upgrade notes. The
  example project will show two owners, a policy and an approval.

**Order of work**

1. Owner scoping
2. Time zones
3. Policies and day columns
4. Absence provider
5. Adjustments
6. Locking and summary
7. Import
8. Final pass on events, docs, example project and version bump

Events are added with the feature they belong to. Owner scoping comes first because everything
else needs the key.
