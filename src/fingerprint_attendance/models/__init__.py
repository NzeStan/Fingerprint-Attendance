"""Concrete models. See :mod:`fingerprint_attendance.models.abstract` for the field
definitions (reusable as abstract bases)."""

from __future__ import annotations

from django.db import models
from django.db.models import Q
from django.db.models.functions import Coalesce

from .abstract import (
    AbstractAttendanceAdjustment,
    AbstractAttendanceDay,
    AbstractAttendanceImport,
    AbstractAttendancePeriod,
    AbstractAttendancePolicy,
    AbstractAuditLog,
    AbstractConsentRecord,
    AbstractDevice,
    AbstractDeviceCommand,
    AbstractDeviceEnrolleeSync,
    AbstractDeviceEventLog,
    AbstractDeviceGroup,
    AbstractEnrollee,
    AbstractEnrollmentAgent,
    AbstractEnrollmentSession,
    AbstractFingerprintTemplate,
    AbstractHoliday,
    AbstractPunch,
    AbstractPunchAdjustment,
    AbstractRetiredPin,
    AbstractShiftAssignment,
    AbstractWebhookDelivery,
    AbstractWebhookEndpoint,
    AbstractWorkSchedule,
    ImmutableRecordError,
    decode_flags,
    encode_flags,
    normalize_algorithm,
)

__all__ = [
    "AttendanceAdjustment",
    "AttendanceDay",
    "AttendanceImport",
    "AttendancePeriod",
    "AttendancePolicy",
    "AuditLog",
    "ConsentRecord",
    "Device",
    "DeviceCommand",
    "DeviceEnrolleeSync",
    "DeviceEventLog",
    "DeviceGroup",
    "Enrollee",
    "EnrollmentAgent",
    "EnrollmentSession",
    "FingerprintTemplate",
    "Holiday",
    "ImmutableRecordError",
    "Punch",
    "PunchAdjustment",
    "RetiredPin",
    "ShiftAssignment",
    "WebhookDelivery",
    "WebhookEndpoint",
    "WorkSchedule",
    "decode_flags",
    "encode_flags",
    "normalize_algorithm",
]


def _unique_per_owner(name: str, *fields: str) -> models.UniqueConstraint:
    """Unique within one owner. Rows without an owner share one namespace, which keeps the
    global uniqueness of 0.1.0. An expression, because NULL owner keys never collide."""
    return models.UniqueConstraint(Coalesce("owner_key", models.Value("")), *fields, name=name)


class DeviceGroup(AbstractDeviceGroup):
    class Meta(AbstractDeviceGroup.Meta):
        constraints = [_unique_per_owner("fpa_group_name_owner", "name")]


class Device(AbstractDevice):
    class Meta(AbstractDevice.Meta):
        indexes = [models.Index(fields=["status", "last_seen_at"], name="fpa_device_status_seen")]


class Enrollee(AbstractEnrollee):
    class Meta(AbstractEnrollee.Meta):
        constraints = [_unique_per_owner("fpa_enrollee_pin_owner", "device_pin")]


class RetiredPin(AbstractRetiredPin):
    class Meta(AbstractRetiredPin.Meta):
        constraints = [_unique_per_owner("fpa_retired_pin_owner", "pin")]


class ConsentRecord(AbstractConsentRecord):
    class Meta(AbstractConsentRecord.Meta):
        indexes = [models.Index(fields=["enrollee", "withdrawn_at"], name="fpa_consent_active")]


class EnrollmentAgent(AbstractEnrollmentAgent):
    class Meta(AbstractEnrollmentAgent.Meta):
        pass


class FingerprintTemplate(AbstractFingerprintTemplate):
    class Meta(AbstractFingerprintTemplate.Meta):
        constraints = [
            models.UniqueConstraint(fields=["enrollee", "finger_index", "algorithm_version"],
                                    name="fpa_template_unique_finger_algo"),
            models.CheckConstraint(condition=Q(finger_index__gte=0, finger_index__lte=9),
                                   name="fpa_template_finger_range"),
        ]


class DeviceEnrolleeSync(AbstractDeviceEnrolleeSync):
    class Meta(AbstractDeviceEnrolleeSync.Meta):
        constraints = [
            models.UniqueConstraint(fields=["device", "enrollee"], name="fpa_sync_unique"),
        ]


class EnrollmentSession(AbstractEnrollmentSession):
    class Meta(AbstractEnrollmentSession.Meta):
        constraints = [
            models.CheckConstraint(
                condition=(Q(device__isnull=False, agent__isnull=True)
                           | Q(device__isnull=True, agent__isnull=False)),
                name="fpa_session_one_target",
            ),
        ]


class DeviceCommand(AbstractDeviceCommand):
    class Meta(AbstractDeviceCommand.Meta):
        indexes = [
            models.Index(fields=["device", "status", "id"], name="fpa_cmd_device_queue"),
            models.Index(fields=["status", "next_attempt_at"], name="fpa_cmd_retry"),
        ]


class Punch(AbstractPunch):
    class Meta(AbstractPunch.Meta):
        indexes = [
            models.Index(fields=["enrollee", "punched_at"], name="fpa_punch_enrollee_time"),
            models.Index(fields=["device", "punched_at"], name="fpa_punch_device_time"),
            models.Index(fields=["raw_pin", "punched_at"], name="fpa_punch_pin_time"),
        ]


class PunchAdjustment(AbstractPunchAdjustment):
    class Meta(AbstractPunchAdjustment.Meta):
        pass


class AttendanceDay(AbstractAttendanceDay):
    class Meta(AbstractAttendanceDay.Meta):
        constraints = [
            models.UniqueConstraint(fields=["enrollee", "work_date"], name="fpa_day_unique"),
        ]
        indexes = [models.Index(fields=["work_date", "status"], name="fpa_day_date_status")]


class AttendancePolicy(AbstractAttendancePolicy):
    class Meta(AbstractAttendancePolicy.Meta):
        constraints = [
            _unique_per_owner("fpa_policy_version_owner", "scope", "target", "version"),
        ]


class AttendanceImport(AbstractAttendanceImport):
    class Meta(AbstractAttendanceImport.Meta):
        pass


class AttendanceAdjustment(AbstractAttendanceAdjustment):
    class Meta(AbstractAttendanceAdjustment.Meta):
        constraints = [
            models.CheckConstraint(condition=Q(end_date__gte=models.F("start_date")),
                                   name="fpa_adjustment_dates"),
        ]
        indexes = [
            models.Index(fields=["enrollee", "status", "start_date"], name="fpa_adj_enrollee"),
        ]


class AttendancePeriod(AbstractAttendancePeriod):
    class Meta(AbstractAttendancePeriod.Meta):
        constraints = [
            models.CheckConstraint(condition=Q(end_date__gte=models.F("start_date")),
                                   name="fpa_period_dates"),
        ]


class Holiday(AbstractHoliday):
    class Meta(AbstractHoliday.Meta):
        pass


class WorkSchedule(AbstractWorkSchedule):
    class Meta(AbstractWorkSchedule.Meta):
        constraints = [_unique_per_owner("fpa_schedule_name_owner", "name")]


class ShiftAssignment(AbstractShiftAssignment):
    class Meta(AbstractShiftAssignment.Meta):
        constraints = [
            models.CheckConstraint(
                condition=Q(enrollee__isnull=False) | Q(device_group__isnull=False),
                name="fpa_shift_has_target",
            ),
        ]


class DeviceEventLog(AbstractDeviceEventLog):
    class Meta(AbstractDeviceEventLog.Meta):
        pass


class AuditLog(AbstractAuditLog):
    class Meta(AbstractAuditLog.Meta):
        pass


class WebhookEndpoint(AbstractWebhookEndpoint):
    class Meta(AbstractWebhookEndpoint.Meta):
        pass


class WebhookDelivery(AbstractWebhookDelivery):
    class Meta(AbstractWebhookDelivery.Meta):
        indexes = [models.Index(fields=["status", "next_attempt_at"], name="fpa_webhook_retry")]
