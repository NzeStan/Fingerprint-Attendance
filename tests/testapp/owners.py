"""Two companies, told apart by a prefix: ``acme-...`` and ``zeta-...``."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

from fingerprint_attendance.approvals import PermissionApprovalBackend
from fingerprint_attendance.calendar.absences import AbsenceInfo, BaseAbsenceProvider
from fingerprint_attendance.owners import ALL_OWNERS, BaseOwnerResolver

KEYS = {"acme", "zeta"}
#: serial number -> owner, for devices whose owner changes during a test
DEVICES: dict[str, str] = {}
ABSENCES: list[Any] = []
SUBMITTED: list[Any] = []


def _prefix(value: str) -> str | None:
    key = str(value).split("-")[0].lower()
    return key if key in KEYS else None


class PrefixResolver(BaseOwnerResolver):
    def for_device(self, serial_number: str) -> str | None:
        return DEVICES.get(serial_number) or _prefix(serial_number)

    def for_enrollee(self, enrollee: Any) -> str | None:
        return _prefix(enrollee.employee.staff_number)

    def for_request(self, request: Any) -> Any:
        user = request.user
        if getattr(user, "username", "") == "admin":
            return ALL_OWNERS
        return _prefix(getattr(user, "username", ""))


class ListAbsenceProvider(BaseAbsenceProvider):
    def get_absences(self, employee: Any, start: date, end: date) -> Any:
        return [a for a in ABSENCES
                if start <= (a.date if isinstance(a, AbsenceInfo) else a["date"]) <= end]


class RecordingBackend(PermissionApprovalBackend):
    """Routes requests elsewhere and never lets the requester approve."""

    def submitted(self, adjustment: Any) -> None:
        SUBMITTED.append(adjustment)

    def can_approve(self, adjustment: Any, by: Any) -> bool:
        return super().can_approve(adjustment, by) and adjustment.requested_by_id != by.pk


def double_shift_bonus(ctx: Any, policy: Any, credit: Decimal) -> Decimal:
    return Decimal("2") if ctx.worked and ctx.worked.total_seconds() >= 14 * 3600 else credit


def lagos_or_new_york(enrollee: Any, default: Any) -> Any:
    return "America/New_York" if enrollee.device_pin == "77" else None
