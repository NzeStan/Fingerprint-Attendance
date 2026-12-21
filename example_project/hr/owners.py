"""Tells the package which company a device, an employee or a request belongs to. The company
code is the owner key; the package itself knows nothing about companies."""

from __future__ import annotations

from typing import Any

from fingerprint_attendance.owners import ALL_OWNERS, BaseOwnerResolver

from .models import Company, CompanyDevice


class CompanyResolver(BaseOwnerResolver):
    def for_device(self, serial_number: str) -> str | None:
        # asked on every device request: cache this lookup in a real project
        return (CompanyDevice.objects.filter(serial_number=serial_number)
                .values_list("company__code", flat=True).first())

    def for_enrollee(self, enrollee: Any) -> str | None:
        company = enrollee.employee.company
        return company.code if company else None

    def for_request(self, request: Any) -> Any:
        user = request.user
        if user.is_superuser:
            return ALL_OWNERS
        return Company.objects.filter(staff=user.pk).values_list("code", flat=True).first()
