from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = ("Fill in owner_key on rows created before OWNER_RESOLVER was set, and list what "
            "could not be determined.")

    def handle(self, *args: Any, **options: Any) -> None:
        from fingerprint_attendance import owners
        from fingerprint_attendance.services import assign_owner_keys

        if not owners.enabled():
            raise CommandError("OWNER_RESOLVER is not set")
        report = assign_owner_keys()
        for name, count in report["assigned"].items():
            if count:
                self.stdout.write(f"{name}: {count} assigned")
        for name, count in report["unassigned"].items():
            self.stdout.write(self.style.WARNING(f"{name}: {count} without an owner"))
        if not report["unassigned"]:
            self.stdout.write("every row has an owner")
