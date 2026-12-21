"""The project's own employee model (EMPLOYEE_MODEL = "hr.Employee")."""

from __future__ import annotations

from django.conf import settings
from django.db import models


class Company(models.Model):
    code = models.SlugField(max_length=64, unique=True, help_text="Used as owner_key")
    name = models.CharField(max_length=100)
    staff = models.ManyToManyField(settings.AUTH_USER_MODEL, blank=True, related_name="companies",
                                   help_text="Users who work with this company's attendance")

    class Meta:
        verbose_name_plural = "companies"

    def __str__(self) -> str:
        return self.name


class CompanyDevice(models.Model):
    """Which company a device serial number belongs to. Unlisted devices stay pending."""

    serial_number = models.CharField(max_length=64, unique=True)
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="devices")

    def __str__(self) -> str:
        return self.serial_number


class Employee(models.Model):
    # null only for databases created before companies were added to this example
    company = models.ForeignKey(Company, null=True, on_delete=models.PROTECT,
                                related_name="employees")
    staff_id = models.CharField(max_length=20, unique=True)
    badge_number = models.CharField(max_length=9, unique=True, help_text="Used as device PIN")
    first_name = models.CharField(max_length=50)
    last_name = models.CharField(max_length=50)
    department = models.CharField(max_length=100, blank=True)
    overtime_eligible = models.BooleanField(default=True)

    def __str__(self) -> str:
        return f"{self.first_name} {self.last_name}"


class Leave(models.Model):
    """Approved leave, read by hr.attendance.LeaveProvider."""

    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name="leave")
    kind = models.CharField(max_length=32, default="annual_leave")
    start = models.DateField()
    end = models.DateField()
    paid = models.BooleanField(default=True)

    def __str__(self) -> str:
        return f"{self.employee}: {self.kind} {self.start} to {self.end}"


class WebhookEvent(models.Model):
    """What our sample webhook receiver stored."""

    delivery_id = models.CharField(max_length=64, unique=True)
    event = models.CharField(max_length=64)
    payload = models.JSONField()
    received_at = models.DateTimeField(auto_now_add=True)
