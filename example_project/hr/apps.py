from __future__ import annotations

from django.apps import AppConfig


class HrConfig(AppConfig):
    name = "hr"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        # a custom status used by the custom processor
        from django.db.models.signals import post_delete, post_save
        from fingerprint_attendance.registry import attendance_statuses

        from .hooks import leave_changed

        attendance_statuses.register("overtime", "Worked overtime")
        for signal in (post_save, post_delete):
            signal.connect(leave_changed, sender="hr.Leave", dispatch_uid="hr.leave_changed")
