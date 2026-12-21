# Upgrading

The project follows [semantic versioning](https://semver.org/). Before `1.0`, minor releases
may contain breaking changes, which are always listed in the [changelog](changelog.md) under
**Changed** or **Removed**, with migration steps here.

General procedure:

1. Read the changelog entries between your version and the target.
2. Upgrade in a staging environment and run `python manage.py check` (new settings are
   validated), then `python manage.py migrate`.
3. If the release adds settings, their defaults preserve previous behaviour unless the
   changelog says otherwise.
4. Devices need no changes unless a protocol change is noted.

Encryption keys: never remove a key from `TEMPLATE_ENCRYPTION_KEYS` until
`fpa_rotate_template_keys` has completed.

Changing `EMPLOYEE_MODEL` after the first migration needs a manual migration (like
`AUTH_USER_MODEL`): add a new relation, copy data, and swap.

## 0.2.0

```bash
pip install -U django-fingerprint-attendance     # add [xlsx] for Excel files
python manage.py check && python manage.py migrate
```

Settings, imports, URLs and response fields of 0.1.0 keep working. New behaviour is off until
you configure it. Check these points:

- **Migration.** `0002` adds tables and nullable columns and replaces the global unique
  constraints on PINs, schedule names and group names. No row is changed. Stored attendance
  days keep their values; credit and minutes are empty on them until they are recomputed. To
  fill them: `python manage.py fpa_recompute_attendance --from 2026-01-01 --to 2026-12-31`.
- **Going back.** `migrate fingerprint_attendance 0001` works, but drops adjustments, policies,
  periods, imports and owner keys, and refuses when two owners already use the same PIN or name.
- **Webhooks.** An endpoint without an `events` list now also receives `adjustment_*` and
  `period_*`. `REALTIME_EVENTS` by default also includes them and `attendance_computed`.
- **Device group timezone.** Groups have a new `timezone`, empty by default. When set, devices
  of the group without their own timezone use it.
- **Custom processors** based on `FirstInLastOutProcessor` keep working. The default processor's
  version is now `filo-2`.
- **Corrections that change results** are listed under *Fixed* in the [changelog](changelog.md).
- **Turning on `OWNER_RESOLVER`** for an existing installation: set it, run `fpa_sync_owners`,
  then give the remaining rows an `owner_key` in the admin. Until then they are hidden.

## 0.1.0

First release.
