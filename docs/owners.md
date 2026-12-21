# Several owners (multi-tenant)

One installation can serve several separate organisations, sites or customers. The package does
not know what an owner is: you give it an opaque string, the **owner key**, and it keeps the
records of each key apart. Without `OWNER_RESOLVER` nothing is tagged or filtered, and
everything works as if there were one owner.

## Turn it on

```python
# myapp/owners.py
from fingerprint_attendance.owners import ALL_OWNERS, BaseOwnerResolver

class CompanyResolver(BaseOwnerResolver):
    def for_device(self, serial_number):
        """None = unknown device: it stays pending and cannot be approved."""
        row = RegisteredDevice.objects.filter(serial_number=serial_number).first()
        return row and row.company.code

    def for_enrollee(self, enrollee):
        return enrollee.employee.company.code

    def for_request(self, request):
        if request.user.is_superuser:
            return ALL_OWNERS                    # platform staff
        return request.user.company_code or None  # None = sees nothing
```

```python
FINGERPRINT_ATTENDANCE["OWNER_RESOLVER"] = "myapp.owners.CompanyResolver"
```

```bash
python manage.py fpa_sync_owners   # tags existing rows, lists what it could not determine
```

Rows without an owner are hidden from everyone except `ALL_OWNERS`. `fpa_sync_owners` reports
them, and so does the `fpa.W005` check (`migrate` and `check --database default`). Set their
`owner_key` in the admin.

Rules for keys: at most 64 characters, and never reuse one for a different owner. `for_device`
runs on **every** device request, so keep it fast (cache the lookup).

## What is separated

| Area | With scoping on |
|---|---|
| REST API, exports, admin | Callers see and change only their owner's records. Other owners' ids answer 404. |
| ADMS | The owner comes from the serial number. Unknown devices stay `pending_approval`, and their data stays on the device. |
| Sync | People are only ever sent to devices of their own owner, whatever the sync strategy returns. |
| PINs and names | Device PINs, schedule names and group names are unique per owner instead of globally. |
| Signals, hooks, webhooks, realtime | Every payload has `owner_key`. A webhook endpoint receives only events of its own `owner_key`; **an endpoint without one receives nothing**. A WebSocket client only joins its owner's groups. |
| Policies, locks, schedules, holidays | Belong to one owner. Create one per owner. |
| Enrollment agents | Work for the owner they were created for. |

Records with their own `owner_key`: devices, device groups, enrollees, retired PINs, punches,
attendance days, adjustments, policies, periods, import batches, schedules, shift assignments,
holidays, webhook endpoints, enrollment agents, device events and the audit log. Others, such
as templates and commands, follow their enrollee or device.

`owner_key` appears in API responses only while scoping is on. `ALL_OWNERS` callers must pass it
when they create something owned (`"owner_key": "acme"`); for everyone else it is set for them,
whatever they send.

## In your own code

Service functions are trusted code: they do not look at a request. Scope what you pass in.

```python
from fingerprint_attendance import owners, services

mine = owners.scope_request(AttendanceDay.objects.all(), request)
rows = services.summary(None, start, end, owner_key="acme")
services.create_policy("Standard", effective_from=start, owner_key="acme")
```

Custom viewsets that extend the shipped ones are scoped automatically when they go through
`get_queryset()` and the mixin's `filter_queryset()`.

## When a device moves to another owner

Change what `for_device` returns, or call `services.set_device_owner(device, "zeta")`. The
device goes back to *pending approval*, its queued commands are dropped, the previous owner's
people are removed from it, and punches made before the move are never given to the new owner.

## WebSockets

`for_scope(scope)` decides for realtime connections. The default calls `for_request` with an
object that has `user`, `session`, `headers` and `scope`. Override it if your `for_request`
needs anything else.
