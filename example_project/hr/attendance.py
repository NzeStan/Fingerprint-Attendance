"""Attendance extension points: approved leave, and who may approve adjustments."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import date, timedelta
from typing import Any

from fingerprint_attendance.approvals import PermissionApprovalBackend
from fingerprint_attendance.calendar.absences import AbsenceInfo, BaseAbsenceProvider

from .models import Leave


class LeaveProvider(BaseAbsenceProvider):
    """ABSENCE_PROVIDER: approved leave is never reported as absent."""

    def get_absences(self, employee: Any, start: date, end: date) -> Iterator[AbsenceInfo]:
        for leave in Leave.objects.filter(employee=employee, start__lte=end, end__gte=start):
            for offset in range((leave.end - leave.start).days + 1):
                yield AbsenceInfo(leave.start + timedelta(days=offset), type=leave.kind,
                                  paid=leave.paid, reference=f"LEAVE-{leave.pk}")


class FourEyesBackend(PermissionApprovalBackend):
    """APPROVAL_BACKEND: nobody approves their own request."""

    def can_approve(self, adjustment: Any, by: Any) -> bool:
        return super().can_approve(adjustment, by) and adjustment.requested_by_id != by.pk
