# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0] - 2026-12-21

Everything new is off or neutral until you use it. See the upgrade notes for 0.2.0.

### Added

- **Owner scoping**: `OWNER_RESOLVER` returns an opaque `owner_key` for a device serial number,
  an enrollee or a request. Records are tagged with it, and the API, admin, exports, sync,
  signals, webhooks and realtime events are limited to one owner. Device PINs and the names of
  schedules and groups are unique per owner. `fpa_sync_owners`, `services.assign_owner_keys`
  and `services.set_device_owner`.
- **Attendance adjustments** with approval (`AttendanceAdjustment`): create, approve, reject and
  cancel in services, API and admin, with a pluggable `APPROVAL_BACKEND` and an
  `adjustment_types` registry. Approved adjustments are applied on top of the punches.
- **Spreadsheet import** of adjustments and manual punches: versioned CSV and XLSX templates,
  preview with a reason for each rejected row, an error file to correct, and a commit that only
  creates pending adjustments. New `[xlsx]` extra.
- **`ABSENCE_PROVIDER`**: approved absences with type, credit, paid flag and reference.
- **Attendance policies**: effective-dated versions, global, per shift or per group, with grace,
  rounding, breaks, credit rules, overtime and custom rules (`POLICY_GROUP_RESOLVER`,
  `POLICY_CUSTOM_RULES`).
- Attendance days store credit (`Decimal`), worked, late, early-leave and overtime minutes
  (normal, rest day, public holiday), their origin, the absence, and the policy version.
- **Summary** per person as JSON, CSV and XLSX, and **period locks** with `lock_period`,
  `relock_period` and `unlock_period`. Punches for locked dates are stored with the
  `locked_period` flag.
- Events `adjustment_created`, `adjustment_approved`, `adjustment_rejected`,
  `adjustment_status_changed`, `period_locked` and `period_unlocked` as signals, hooks,
  webhooks and realtime events.
- **Time zones**: `ATTENDANCE_ZONE_RESOLVER` computes days in local time per site or person, and
  device groups have a `timezone`.
- `ROSTER_DEFINES_WORKDAYS` (off by default) lets shifts decide the working days.
- Checks `fpa.E025` and `fpa.W005`, settings `IMPORT_MAX_BYTES` and `IMPORT_MAX_ROWS`.

### Changed

- `REALTIME_EVENTS` by default also includes `attendance_computed`, `adjustment_*` and
  `period_*`. Webhook endpoints without an `events` list receive the new events.
- The default processor reads a date range with far fewer queries. Its version is `filo-2`.

### Fixed

- A punch moved to a distant day with a `set_time` adjustment now counts on that day.
- Adjusting a punch recomputes its days also when `PROCESS_ON_INGEST` is off.
- Days whose punches were deleted by `RETENTION_PUNCHES_DAYS` keep their stored result instead of
  turning into `absent` when recomputed.

## [0.1.0] - 2026-09-26

### Added

- Configuration system: `FINGERPRINT_ATTENDANCE` dict, then `FPA_*` environment variables
  with typed casting, then defaults. Lazy and cached, reset on `setting_changed`. System checks
  `fpa.E000`–`fpa.E024` and `fpa.W001`–`fpa.W004`. Generated configuration reference.
- Models with UUID public ids and abstract bases: devices and groups, enrollees (configurable
  `EMPLOYEE_MODEL`), consent records, encrypted templates, per-device sync state, command
  queue, enrollment agents and sessions, immutable punches with adjustments, attendance days,
  holidays, work schedules, shift assignments, device events, audit log, webhooks.
- Template encryption at rest (Fernet/MultiFernet, rotation command, pluggable storage).
- ZKTeco ADMS/Push server: handshake, ATTLOG, OPERLOG, BIODATA, options, getrequest,
  devicecmd, ping, registry, push, querydata, rtdata. Tolerant parsing, a protocol adapter
  with per-device override, and an extensible command registry (FINGERTMP, BIODATA and legacy
  variants).
- Device authentication: auto-registration with approval, IP allowlists, trusted proxies,
  tokens, rate and size limits.
- Command queue: FIFO, dedupe/supersede, render-at-send for sensitive commands, retries with
  backoff, ack timeout, expiry.
- Enrollment: walk-up, remote-triggered, desktop agent API with staged uploads; consent and
  finger rules; algorithm compatibility map.
- Sync engine: strategies (all, device groups, custom), fan-out, incompatibility tracking,
  deletion propagation, backfill, resync, scope reconciliation.
- Punch ingestion pipeline: timezone normalisation, exact and window dedupe, anomaly flags,
  state resolvers, bulk ingestion, events, processing.
- Offline catch-up: cursors committed with data, forced re-upload, clock drift detection and
  auto-correction, backlog recompute, reconciliation report, safe log clearing, capacity
  warnings, health endpoint.
- Attendance processing: pluggable processor (first-in/last-out default), day boundaries
  (calendar, offset, overnight shift-aware), status rules, absence generation.
- Calendar providers: settings, database and `holidays`-library holidays chained with
  runtime overrides; leave and schedule providers; recompute on calendar change.
- REST API (versioned) with per-viewset/action overrides for serializers, permissions,
  filters, pagination, throttles and viewsets; agent API; OpenAPI annotations.
- Signals, hook registry, signed webhooks with retries, Channels realtime, task backends
  (sync, Celery, Django 6 tasks) and periodic jobs.
- Pull mode (pyzk) with import, live capture with gap-fill and reconnect, and device sync.
- Management commands, retention, audit log, log redaction, admin.
- Test utilities: ADMS device simulator and fake pull adapter.
