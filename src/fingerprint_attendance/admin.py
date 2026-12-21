"""Django admin. Raw punches are read-only; templates show metadata only (never bytes)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, ClassVar

from django.contrib import admin, messages
from django.db.models import QuerySet
from django.http import HttpRequest, HttpResponseRedirect
from django.utils.translation import gettext_lazy as _

from . import models, owners, services
from .conf import settings
from .exceptions import FPAError, InvalidInput


def _run(modeladmin: admin.ModelAdmin, request: HttpRequest, queryset: QuerySet,
         func: Any, label: str) -> None:
    ok, failed = 0, 0
    for obj in queryset:
        try:
            func(obj)
            ok += 1
        except FPAError as exc:
            failed += 1
            modeladmin.message_user(request, f"{obj}: {exc.message}", messages.ERROR)
    if ok:
        modeladmin.message_user(request, f"{label}: {ok} done.", messages.SUCCESS)


class OwnerAdminMixin:
    """Limits the admin to the owner ``OWNER_RESOLVER`` returns for the request. Changes
    nothing while owner scoping is off."""

    if TYPE_CHECKING:
        model: ClassVar[Any]

    def get_queryset(self, request: HttpRequest) -> QuerySet:
        return owners.scope_request(super().get_queryset(request), request)  # type: ignore[misc]

    def get_exclude(self, request: HttpRequest, obj: Any = None) -> Any:
        exclude = tuple(super().get_exclude(request, obj) or ())  # type: ignore[misc]
        if owners.enabled() and owners.request_owner(request) is owners.ALL_OWNERS:
            return exclude
        return (*exclude, "owner_key") if hasattr(self.model, "owner_key") else exclude

    def get_list_filter(self, request: HttpRequest) -> Any:
        filters = super().get_list_filter(request)  # type: ignore[misc]
        if not owners.enabled():
            return filters
        if owners.request_owner(request) is owners.ALL_OWNERS:
            return (*filters, "owner_key") if hasattr(self.model, "owner_key") else filters
        # a filter on a relation would list other owners' groups and devices
        return [f for f in filters if not (isinstance(f, str)
                                           and self.model._meta.get_field(f).is_relation)]

    def _scope_choices(self, db_field: Any, request: HttpRequest, kwargs: Any) -> None:
        model = db_field.remote_field.model
        if owners.enabled() and "queryset" not in kwargs and hasattr(model, "owner_key") \
                and model._meta.app_label == "fingerprint_attendance":
            kwargs["queryset"] = owners.scope_request(model._default_manager.all(), request)

    def formfield_for_foreignkey(self, db_field: Any, request: HttpRequest,
                                 **kwargs: Any) -> Any:
        self._scope_choices(db_field, request, kwargs)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)  # type: ignore[misc]

    def formfield_for_manytomany(self, db_field: Any, request: HttpRequest,
                                 **kwargs: Any) -> Any:
        self._scope_choices(db_field, request, kwargs)
        return super().formfield_for_manytomany(db_field, request, **kwargs)  # type: ignore[misc]

    def owner_for(self, request: HttpRequest, obj: Any) -> str | None:
        """Owner of a record being added here."""
        owner = owners.request_owner(request)
        return obj.owner_key or (None if owner is owners.ALL_OWNERS else owner)

    def save_model(self, request: HttpRequest, obj: Any, form: Any, change: bool) -> None:
        if owners.enabled() and hasattr(obj, "owner_key") and not change:
            obj.owner_key = self.owner_for(request, obj)
        super().save_model(request, obj, form, change)  # type: ignore[misc]


class ServiceAddMixin:
    """Records are added through a service; its refusals are shown as messages."""

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def add_with_service(self, request: HttpRequest, obj: Any, values: dict[str, Any]) -> Any:
        raise NotImplementedError

    def save_model(self, request: HttpRequest, obj: Any, form: Any, change: bool) -> None:
        created = self.add_with_service(request, obj, dict(form.cleaned_data))
        obj.__dict__.update(created.__dict__)

    def changeform_view(self, request: HttpRequest, *args: Any, **kwargs: Any) -> Any:
        try:
            return super().changeform_view(request, *args, **kwargs)  # type: ignore[misc]
        except FPAError as exc:
            detail = "; ".join(f"{k}: {v}" for k, v in exc.details.items())
            self.message_user(  # type: ignore[attr-defined]
                request, f"{exc.message} ({detail})" if detail else exc.message, messages.ERROR)
            return HttpResponseRedirect(request.get_full_path())


class ReadOnlyAdminMixin:
    def has_add_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False

    def has_change_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


@admin.register(models.DeviceGroup)
class DeviceGroupAdmin(OwnerAdminMixin, admin.ModelAdmin):
    list_display = ("name", "description", "timezone", "created_at")
    search_fields = ("name",)


@admin.register(models.Device)
class DeviceAdmin(OwnerAdminMixin, admin.ModelAdmin):
    list_display = ("serial_number", "name", "status", "online", "last_seen_at", "location",
                    "fp_algorithm_version", "reported_punch_count", "clock_drift_seconds")
    list_filter = ("status", "mode", "groups")
    search_fields = ("serial_number", "name", "location")
    filter_horizontal = ("groups",)
    readonly_fields = (
        "uuid", "connection_state", "last_ip", "model_name", "firmware_version", "platform",
        "push_version", "last_seen_at", "last_handshake_at", "last_punch_at", "went_offline_at",
        "approved_at", "approved_by", "capabilities", "reported_user_count",
        "reported_template_count", "reported_punch_count", "reported_face_count",
        "log_count_baseline", "capacity_warning_active", "attlog_stamp", "operlog_stamp",
        "attphoto_stamp", "biodata_stamp", "clock_drift_seconds", "clock_checked_at",
        "pull_last_record_at", "created_at", "updated_at",
    )
    exclude = ("token_hash",)
    actions = ["approve", "disable", "resync", "full_resync", "request_info", "sync_time",
               "force_reupload"]

    @admin.display(boolean=True, description=_("online"))
    def online(self, obj: Any) -> bool:
        return bool(obj.is_online)

    @admin.action(description=_("Approve selected devices"), permissions=["change"])
    def approve(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda d: services.approve_device(d, by=request.user),
             "Approved")

    @admin.action(description=_("Disable selected devices"), permissions=["change"])
    def disable(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda d: services.disable_device(d, by=request.user),
             "Disabled")

    @admin.action(description=_("Resync missing users/templates"), permissions=["change"])
    def resync(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda d: services.resync_device(d), "Resync queued")

    @admin.action(description=_("Full resync (push everything again)"), permissions=["change"])
    def full_resync(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda d: services.resync_device(d, full=True),
             "Full resync queued")

    @admin.action(description=_("Ask device for its info / counts"), permissions=["change"])
    def request_info(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset,
             lambda d: services.queue_command(d, "info", {}, created_by=request.user,
                                              dedupe_key="info"), "INFO queued")

    @admin.action(description=_("Set device clock to server time"), permissions=["change"])
    def sync_time(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset,
             lambda d: services.queue_command(d, "set_time", {}, created_by=request.user,
                                              dedupe_key="set_time"), "Set time queued")

    @admin.action(description=_("Force re-upload of stored punches"), permissions=["change"])
    def force_reupload(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset,
             lambda d: services.reset_upload_cursor(d, ("ATTLOG",), by=request.user),
             "Re-upload requested")


class ConsentInline(admin.TabularInline):
    model = models.ConsentRecord
    extra = 0
    fields = ("version", "method", "given_at", "withdrawn_at", "withdrawal_reason")
    readonly_fields = fields
    can_delete = False

    def has_add_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


class TemplateInline(admin.TabularInline):
    model = models.FingerprintTemplate
    extra = 0
    fields = ("finger_index", "algorithm_version", "version", "size", "quality", "source",
              "updated_at")
    readonly_fields = fields
    can_delete = False
    show_change_link = True

    def has_add_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


@admin.register(models.Enrollee)
class EnrolleeAdmin(OwnerAdminMixin, admin.ModelAdmin):
    list_display = ("device_pin", "display_name", "employee", "is_active", "consent_state",
                    "finger_count")
    list_filter = ("is_active", "consent_state", "groups")
    search_fields = ("device_pin", "display_name")
    filter_horizontal = ("groups",)
    readonly_fields = ("uuid", "consent_state", "deactivated_at", "created_at", "updated_at")
    raw_id_fields = ("employee",)
    inlines = [TemplateInline, ConsentInline]
    actions = ["deactivate", "activate", "resync"]

    @admin.display(description=_("fingers"))
    def finger_count(self, obj: Any) -> int:
        return int(obj.templates.count())

    def delete_model(self, request: HttpRequest, obj: Any) -> None:
        services.delete_enrollee(obj, by=request.user)

    @admin.action(description=_("Deactivate (removes from devices)"), permissions=["change"])
    def deactivate(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset,
             lambda e: services.deactivate_enrollee(e, by=request.user), "Deactivated")

    @admin.action(description=_("Activate"), permissions=["change"])
    def activate(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda e: services.activate_enrollee(e, by=request.user),
             "Activated")

    @admin.action(description=_("Resync to devices"), permissions=["change"])
    def resync(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda e: services.resync_enrollee(e), "Resync queued")


@admin.register(models.ConsentRecord)
class ConsentRecordAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("enrollee", "version", "method", "given_at", "withdrawn_at")
    list_filter = ("version", "method")
    search_fields = ("enrollee__device_pin", "enrollee__display_name")


@admin.register(models.FingerprintTemplate)
class FingerprintTemplateAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("enrollee", "finger_index", "algorithm_version", "version", "size",
                    "quality", "source", "updated_at")
    list_filter = ("algorithm_version", "source")
    search_fields = ("enrollee__device_pin", "enrollee__display_name")
    # template_data is deliberately excluded
    fields = ("uuid", "enrollee", "finger_index", "algorithm_version", "version", "size",
              "checksum", "quality", "is_valid", "is_duress", "source", "source_device",
              "source_agent", "created_at", "updated_at")
    readonly_fields = fields

    def delete_model(self, request: HttpRequest, obj: Any) -> None:
        services.delete_template(obj, by=request.user, reason="admin")


@admin.register(models.DeviceEnrolleeSync)
class DeviceEnrolleeSyncAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("device", "enrollee", "status", "user_synced", "last_synced_at")
    list_filter = ("status", "device")
    search_fields = ("enrollee__device_pin", "device__serial_number")


@admin.register(models.DeviceCommand)
class DeviceCommandAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("id", "device", "command_type", "status", "attempts", "return_code",
                    "created_at", "sent_at", "completed_at")
    list_filter = ("status", "command_type")
    search_fields = ("device__serial_number", "correlation_id")
    actions = ["cancel", "retry"]

    @admin.action(description=_("Cancel selected commands"))
    def cancel(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda c: services.cancel_command(c, by=request.user),
             "Cancelled")

    @admin.action(description=_("Retry selected commands"))
    def retry(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda c: services.retry_command(c, by=request.user),
             "Retried")


@admin.register(models.EnrollmentAgent)
class EnrollmentAgentAdmin(OwnerAdminMixin, admin.ModelAdmin):
    list_display = ("name", "algorithm_version", "is_active", "key_prefix", "last_seen_at")
    readonly_fields = ("uuid", "key_prefix", "last_seen_at", "last_ip", "created_at")
    exclude = ("key_hash",)

    def save_model(self, request: HttpRequest, obj: Any, form: Any, change: bool) -> None:
        if not change:
            from .services.enrollment import create_agent

            agent, key = create_agent(obj.name, algorithm_version=obj.algorithm_version,
                                      by=request.user, metadata=obj.metadata,
                                      owner_key=self.owner_for(request, obj))
            obj.pk, obj.uuid = agent.pk, agent.uuid
            self.message_user(request, f"Agent key (shown once): {key}", messages.WARNING)
            return
        super().save_model(request, obj, form, change)


@admin.register(models.EnrollmentSession)
class EnrollmentSessionAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("uuid", "enrollee", "device", "agent", "status", "expires_at")
    list_filter = ("status",)
    exclude = ("metadata",)  # may hold staged (encrypted) templates


@admin.register(models.Punch)
class PunchAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("punched_at", "raw_pin", "enrollee", "device", "state", "source", "flags")
    list_filter = ("source", "state", "device")
    search_fields = ("raw_pin", "enrollee__display_name")
    date_hierarchy = "punched_at"
    list_select_related = ("enrollee", "device")

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


@admin.register(models.PunchAdjustment)
class PunchAdjustmentAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("punch", "action", "new_state", "new_punched_at", "created_at")


@admin.register(models.AttendanceDay)
class AttendanceDayAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("work_date", "enrollee", "status", "credit", "first_in", "last_out",
                    "worked_duration", "day_type", "origin", "policy_version")
    list_filter = ("status", "day_type", "origin")
    date_hierarchy = "work_date"
    search_fields = ("enrollee__device_pin", "enrollee__display_name")


@admin.register(models.AttendanceAdjustment)
class AttendanceAdjustmentAdmin(OwnerAdminMixin, ServiceAddMixin, admin.ModelAdmin):
    list_display = ("enrollee", "adjustment_type", "start_date", "end_date", "proposed_status",
                    "credit", "status", "source", "requested_by", "decided_by")
    list_filter = ("status", "adjustment_type", "source")
    search_fields = ("enrollee__device_pin", "enrollee__display_name", "reference")
    date_hierarchy = "start_date"
    readonly_fields = ("uuid", "source", "requested_by", "status", "decided_by", "decided_at",
                       "decision_note", "import_batch", "metadata")
    raw_id_fields = ("enrollee",)
    actions = ["approve", "reject", "cancel"]

    def add_with_service(self, request: HttpRequest, obj: Any, values: dict[str, Any]) -> Any:
        values.pop("owner_key", None)
        enrollee = values.pop("enrollee")
        if not owners.scope_request(models.Enrollee.objects.filter(pk=enrollee.pk),
                                    request).exists():
            raise InvalidInput("enrollee not found")
        return services.create_adjustment(enrollee, by=request.user, **values)

    @admin.action(description=_("Approve selected adjustments"))
    def approve(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda a: services.approve(a, by=request.user), "Approved")

    @admin.action(description=_("Reject selected adjustments"))
    def reject(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda a: services.reject(a, by=request.user), "Rejected")

    @admin.action(description=_("Cancel selected adjustments"))
    def cancel(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda a: services.cancel(a, by=request.user), "Cancelled")


@admin.register(models.AttendancePolicy)
class AttendancePolicyAdmin(OwnerAdminMixin, ServiceAddMixin, admin.ModelAdmin):
    list_display = ("name", "version", "scope", "target", "effective_from")
    list_filter = ("scope",)
    readonly_fields = ("uuid", "version", "created_by", "created_at")

    def add_with_service(self, request: HttpRequest, obj: Any, values: dict[str, Any]) -> Any:
        values["owner_key"] = self.owner_for(request, obj)
        return services.create_policy(values.pop("name"), by=request.user, **values)


@admin.register(models.AttendancePeriod)
class AttendancePeriodAdmin(OwnerAdminMixin, ServiceAddMixin, admin.ModelAdmin):
    list_display = ("name", "start_date", "end_date", "status", "locked_by", "locked_at")
    list_filter = ("status",)
    readonly_fields = ("uuid", "status", "locked_at", "locked_by", "unlocked_at", "unlocked_by")
    actions = ["lock", "unlock"]

    def has_add_permission(self, request: HttpRequest) -> bool:
        return self.has_lock_permission(request)

    def add_with_service(self, request: HttpRequest, obj: Any, values: dict[str, Any]) -> Any:
        values["owner_key"] = self.owner_for(request, obj)
        return services.lock_period(values.pop("start_date"), values.pop("end_date"),
                                    by=request.user, **values)

    def has_lock_permission(self, request: HttpRequest) -> bool:
        return request.user.has_perm("fingerprint_attendance.lock_attendanceperiod")

    def has_unlock_permission(self, request: HttpRequest) -> bool:
        return request.user.has_perm("fingerprint_attendance.unlock_attendanceperiod")

    @admin.action(description=_("Lock again"), permissions=["lock"])
    def lock(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda p: services.relock_period(p, by=request.user),
             "Locked")

    @admin.action(description=_("Unlock"), permissions=["unlock"])
    def unlock(self, request: HttpRequest, queryset: QuerySet) -> None:
        _run(self, request, queryset, lambda p: services.unlock_period(p, by=request.user),
             "Unlocked")


@admin.register(models.AttendanceImport)
class AttendanceImportAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("created_at", "kind", "filename", "status", "uploaded_by", "committed_by")
    list_filter = ("status", "kind")


@admin.register(models.Holiday)
class HolidayAdmin(OwnerAdminMixin, admin.ModelAdmin):
    list_display = ("date", "name", "scope", "recurring", "is_cancelled", "is_paid")
    list_filter = ("scope", "recurring", "is_cancelled")
    search_fields = ("name",)


if settings.SCHEDULE_MODELS_ENABLED:
    @admin.register(models.WorkSchedule)
    class WorkScheduleAdmin(OwnerAdminMixin, admin.ModelAdmin):
        list_display = ("name", "start_time", "end_time", "crosses_midnight")

    @admin.register(models.ShiftAssignment)
    class ShiftAssignmentAdmin(OwnerAdminMixin, admin.ModelAdmin):
        list_display = ("schedule", "enrollee", "device_group", "start_date", "end_date",
                        "priority")


@admin.register(models.DeviceEventLog)
class DeviceEventLogAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("created_at", "device", "event_type", "op_code", "message")
    list_filter = ("event_type",)


@admin.register(models.AuditLog)
class AuditLogAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("created_at", "actor_repr", "action", "object_type", "object_repr")
    list_filter = ("action",)
    search_fields = ("actor_repr", "object_repr", "object_id")

    def has_delete_permission(self, request: HttpRequest, obj: Any = None) -> bool:
        return False


@admin.register(models.WebhookEndpoint)
class WebhookEndpointAdmin(OwnerAdminMixin, admin.ModelAdmin):
    list_display = ("name", "url", "is_active")


@admin.register(models.WebhookDelivery)
class WebhookDeliveryAdmin(OwnerAdminMixin, ReadOnlyAdminMixin, admin.ModelAdmin):
    list_display = ("created_at", "endpoint", "event", "status", "attempts", "response_status")
    list_filter = ("status", "event")
