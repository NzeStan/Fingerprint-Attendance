"""Two companies, a policy, leave, an approved correction and a locked month, without hardware."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from fingerprint_attendance import services
from fingerprint_attendance.models import Device, Enrollee

from hr.models import Company, CompanyDevice, Employee, Leave

#: a finished Monday to Friday, always in the past
MONDAY = date(2026, 7, 6)
COMPANIES = (("acme", "Acme Ltd", "ACME0001", 101), ("zeta", "Zeta Ltd", "ZETA0001", 201))


class Command(BaseCommand):
    help = "Create demo data for two companies and print their attendance summaries."

    def handle(self, *args: Any, **options: Any) -> None:
        if Company.objects.filter(code__in=[c[0] for c in COMPANIES]).exists():
            self.stdout.write("The demo data is already there.")
        else:
            with transaction.atomic():
                for company in COMPANIES:
                    self.seed(*company)
        for code, name, _, _ in COMPANIES:
            self.stdout.write(self.style.MIGRATE_HEADING(f"{name} (owner_key={code})"))
            for row in services.summary(None, MONDAY, MONDAY + timedelta(days=4),
                                        owner_key=code):
                self.stdout.write(
                    f"  {row['display_name']:<14} credit {row['total_credit']}  "
                    f"late {row['late_count']}  overtime {row['overtime_minutes']['normal']} min"
                    f"  paid absence {sum(v['days'] for v in row['paid_absences'].values())}"
                    f"  unpaid {row['unpaid_absences']}  locked {row['locked']}")

    def seed(self, code: str, name: str, serial: str, badge: int) -> None:
        users = get_user_model().objects
        # no usable password: set one with "manage.py changepassword" to log in
        clerk = users.create_user(f"{code}-clerk", is_staff=True)
        manager = users.create_user(f"{code}-manager", is_staff=True)
        manager.user_permissions.set(Permission.objects.filter(codename__in=(
            "approve_attendanceadjustment", "reject_attendanceadjustment",
            "view_attendanceday", "view_attendanceadjustment")))
        manager = users.get(pk=manager.pk)  # permissions are cached on the instance
        company = Company.objects.create(code=code, name=name)
        company.staff.set([clerk, manager])

        CompanyDevice.objects.create(serial_number=serial, company=company)
        device = Device.objects.create(serial_number=serial, name=f"{name} entrance")
        services.approve_device(device)
        services.create_policy(
            "Office", effective_from=date(2026, 1, 1), owner_key=code, recompute=False,
            round_in_minutes=5, round_in_mode="up", overtime_after_minutes=30,
            credit_rules=[
                {"credit": "1.0", "in_before": "10:00", "min_worked_minutes": 420},
                {"credit": "0.5", "min_worked_minutes": 240},
            ])

        people = []
        for offset, (first, last) in enumerate((("Ada", "Obi"), ("Ben", "Cole"))):
            employee = Employee.objects.create(
                staff_id=f"{code.upper()}-{offset + 1}", badge_number=str(badge + offset),
                first_name=first, last_name=last, company=company)
            people.append(services.create_enrollee(employee))
        ada, ben = people

        # Ada works Monday to Wednesday (late on Tuesday), then is on leave
        Leave.objects.create(employee=ada.employee, kind="annual_leave",
                             start=MONDAY + timedelta(days=3), end=MONDAY + timedelta(days=4))
        for day, start, end in ((0, "07:55", "18:30"), (1, "08:40", "17:05"),
                                (2, "07:58", "17:00")):
            self.punch(ada, device, day, start)
            self.punch(ada, device, day, end)
        # Ben forgets to clock out on Monday and stays away on Friday
        self.punch(ben, device, 0, "08:00")
        for day in (1, 2, 3):
            self.punch(ben, device, day, "08:00")
            self.punch(ben, device, day, "17:00")
        # days without punches: leave and absence (a periodic job does this every night)
        Enrollee.objects.filter(owner_key=code).update(created_at=timezone.make_aware(
            datetime(2026, 1, 1)))  # they "joined" in January
        for day in range(5):
            services.generate_absences(MONDAY + timedelta(days=day), force=True)

        # the clerk asks for a correction, the manager approves it, the week is closed
        request = services.create_adjustment(
            ben, start_date=MONDAY, adjustment_type="missed_clock_out", clock_out="17:00",
            reason="Forgot to clock out", by=clerk)
        services.approve(request, by=manager, note="Confirmed by the supervisor")
        services.lock_period(MONDAY, MONDAY + timedelta(days=4), owner_key=code,
                             name="Demo week", by=manager)

    def punch(self, enrollee: Any, device: Any, day: int, clock: str) -> None:
        when = datetime.combine(MONDAY + timedelta(days=day),
                                datetime.strptime(clock, "%H:%M").time())
        services.create_manual_punch(enrollee, timezone.make_aware(when), device=device)
