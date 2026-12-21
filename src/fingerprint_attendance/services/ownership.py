"""Filling in ``owner_key`` on rows created before ``OWNER_RESOLVER`` was set."""

from __future__ import annotations

from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Subquery

from .. import owners
from ..exceptions import NotAllowed
from ..utils.logging import get_logger
from .audit import log_action

logger = get_logger(__name__)

#: model -> relations its owner can be copied from, best first
_DERIVED: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Punch", ("enrollee", "device")),
    ("AttendanceDay", ("enrollee",)),
    ("AttendanceAdjustment", ("enrollee",)),
    ("DeviceEventLog", ("device",)),
    ("ShiftAssignment", ("enrollee", "device_group", "schedule")),
    ("Holiday", ("enrollee", "device_group")),
)


def _from_members(model: Any, relations: tuple[str, ...]) -> int:
    """Groups and schedules: use the owner all their members agree on."""
    changed = 0
    for obj in model.objects.filter(owner_key__isnull=True):
        keys: set[Any] = set()
        for relation in relations:
            name, _, lookup = relation.partition(".")
            column = f"{lookup}__owner_key" if lookup else "owner_key"
            keys |= set(getattr(obj, name).values_list(column, flat=True))
        keys.discard(None)
        if len(keys) == 1:
            changed += _tag(model, obj, keys.pop())
    return changed


def _tag(model: Any, obj: Any, key: str | None) -> int:
    if key is None:
        return 0
    try:
        with transaction.atomic():
            return int(model.objects.filter(pk=obj.pk, owner_key__isnull=True)
                       .update(owner_key=key))
    except IntegrityError:
        logger.warning("cannot give %s to owner %s: that owner already has one", obj, key)
        return 0


def assign_owner_keys() -> dict[str, dict[str, int]]:
    """Tag every untagged row whose owner can be determined. Safe to run again.

    Returns ``{"assigned": {model: n}, "unassigned": {model: n}}``. Rows left unassigned
    (shared groups, schedules, webhooks, ...) are invisible to scoped callers until you set
    their ``owner_key``, for example in the admin.
    """
    from .. import models

    if not owners.enabled():
        raise NotAllowed("OWNER_RESOLVER is not set", code="owner_scoping_off")
    assigned: dict[str, int] = {}
    assigned["Device"] = sum(
        _tag(models.Device, d, owners.device_owner(d.serial_number))
        for d in models.Device.objects.filter(owner_key__isnull=True))
    assigned["Enrollee"] = sum(
        _tag(models.Enrollee, e, owners.enrollee_owner(e))
        for e in models.Enrollee.objects.select_related("employee")
        .filter(owner_key__isnull=True))
    assigned["DeviceGroup"] = _from_members(models.DeviceGroup, ("enrollees", "devices"))
    assigned["WorkSchedule"] = _from_members(
        models.WorkSchedule, ("assignments.enrollee", "assignments.device_group"))
    for name, relations in _DERIVED:
        model = getattr(models, name)
        assigned[name] = 0
        for relation in relations:
            related = model._meta.get_field(relation).related_model
            source = related.objects.filter(pk=OuterRef(f"{relation}_id")).values("owner_key")[:1]
            assigned[name] += model.objects.filter(
                owner_key__isnull=True,
                **{f"{relation}__owner_key__isnull": False}).update(owner_key=Subquery(source))
    log_action("owners.assign", metadata={k: v for k, v in assigned.items() if v})
    return {"assigned": assigned, "unassigned": unassigned_rows()}


def unassigned_rows() -> dict[str, int]:
    """Rows without an owner, per model (history tables and retired PINs are left out)."""
    from django.apps import apps

    from ..models.abstract import OwnedModel

    skip = {"AuditLog", "DeviceEventLog", "RetiredPin"}
    counts = {}
    for model in apps.get_app_config("fingerprint_attendance").get_models():
        if issubclass(model, OwnedModel) and model.__name__ not in skip:
            count = model._default_manager.filter(owner_key__isnull=True).count()
            if count:
                counts[model.__name__] = count
    return counts
