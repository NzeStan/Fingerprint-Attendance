"""Owner scoping (the multi-tenant hook).

The package does not know what an owner is. Set ``OWNER_RESOLVER`` to a
:class:`BaseOwnerResolver` subclass that returns an opaque string (``owner_key``) and every
record is tagged with it; queries, the API, exports, webhooks and realtime events are then
limited to one owner. With ``OWNER_RESOLVER`` unset nothing is tagged or filtered.

Scoping fails closed: a request that resolves to ``None`` sees nothing. Return
:data:`ALL_OWNERS` for platform administrators who may see every owner.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

from django.core.exceptions import FieldDoesNotExist, ImproperlyConfigured

from .conf import settings
from .exceptions import InvalidInput


class _AllOwners:
    """Sentinel: no owner restriction."""

    def __repr__(self) -> str:
        return "ALL_OWNERS"


ALL_OWNERS: Any = _AllOwners()

OWNER_KEY_MAX = 64


class BaseOwnerResolver:
    """Subclass this and point ``OWNER_RESOLVER`` at it. Keys are strings of at most 64
    characters; never reuse one for a different owner."""

    def for_device(self, serial_number: str) -> str | None:
        """Owner of a device serial number. ``None`` means unknown: a new device stays pending,
        and an ``owner_key`` already stored on the device is kept."""
        return None

    def for_enrollee(self, enrollee: Any) -> str | None:
        """Owner of an enrollee. ``enrollee.employee`` is always available; the enrollee itself
        may not be saved yet."""
        raise NotImplementedError

    def for_request(self, request: Any) -> Any:
        """Owner the caller may see: a key, :data:`ALL_OWNERS`, or ``None`` for nothing."""
        raise NotImplementedError

    def for_scope(self, scope: dict[str, Any]) -> Any:
        """Owner for a WebSocket connection (Channels ``scope``). The default hands
        :meth:`for_request` an object with ``user``, ``session``, ``scope`` and ``headers``."""
        headers = {k.decode("latin-1").title(): v.decode("latin-1")
                   for k, v in scope.get("headers") or []}
        return self.for_request(SimpleNamespace(
            user=scope.get("user"), session=scope.get("session"), scope=scope, headers=headers,
            META={}, GET={}))


def enabled() -> bool:
    return bool(settings.OWNER_RESOLVER)


def get_resolver() -> Any:
    obj = settings.import_("OWNER_RESOLVER")
    return obj() if isinstance(obj, type) else obj


def _clean(value: Any) -> Any:
    if value is None or value is ALL_OWNERS:
        return value
    text = str(value)
    if not text:
        return None
    if len(text) > OWNER_KEY_MAX:
        raise ImproperlyConfigured(f"owner keys are limited to {OWNER_KEY_MAX} characters")
    return text


def _single(value: Any, method: str) -> str | None:
    value = _clean(value)
    if value is ALL_OWNERS:
        raise ImproperlyConfigured(f"OWNER_RESOLVER.{method} must return one owner")
    return value


# --------------------------------------------------------------------------- resolution


def device_owner(serial_number: str) -> str | None:
    if not enabled():
        return None
    return _single(get_resolver().for_device(serial_number), "for_device")


def enrollee_owner(enrollee: Any) -> str | None:
    if not enabled():
        return None
    return _single(get_resolver().for_enrollee(enrollee), "for_enrollee")


def employee_owner(employee: Any) -> str | None:
    """Owner of an employee who may not be enrolled yet."""
    if not enabled() or employee is None:
        return None
    from .models import Enrollee

    return enrollee_owner(Enrollee(employee=employee))


def scope_owner(scope: dict[str, Any]) -> Any:
    """Owner of a WebSocket connection."""
    if not enabled():
        return ALL_OWNERS
    return _clean(get_resolver().for_scope(scope))


def request_owner(request: Any) -> Any:
    """``ALL_OWNERS`` when scoping is off; otherwise what the resolver says (``None`` hides
    everything). Enrollment agents always act for their own owner."""
    if not enabled():
        return ALL_OWNERS
    if request is None:
        return None
    from .models import EnrollmentAgent

    user = getattr(request, "user", None)
    if isinstance(user, EnrollmentAgent):
        return user.owner_key
    return _clean(get_resolver().for_request(request))


# --------------------------------------------------------------------------- scoping

#: models without their own ``owner_key`` column -> lookups of the records that have it
OWNER_LOOKUPS: dict[str, tuple[str, ...]] = {
    "consentrecord": ("enrollee__owner_key",),
    "fingerprinttemplate": ("enrollee__owner_key",),
    "enrollmentsession": ("enrollee__owner_key",),
    "deviceenrolleesync": ("device__owner_key", "enrollee__owner_key"),
    "devicecommand": ("device__owner_key",),
    "punchadjustment": ("punch__owner_key",),
    "webhookdelivery": ("endpoint__owner_key",),
}


def scope(queryset: Any, owner: Any, *, lookup: str | None = None) -> Any:
    """Limit ``queryset`` to ``owner``. No-op when scoping is off or for ``ALL_OWNERS``."""
    if not enabled() or owner is ALL_OWNERS:
        return queryset
    if owner is None:
        return queryset.none()
    if lookup:
        return queryset.filter(**{lookup: owner})
    meta = queryset.model._meta
    if meta.app_label == "fingerprint_attendance" and meta.model_name in OWNER_LOOKUPS:
        queryset = queryset.filter(**dict.fromkeys(OWNER_LOOKUPS[meta.model_name], owner))
        if meta.model_name == "devicecommand":
            # commands about a previous owner's people stay hidden after a device moves
            from django.db.models import Q

            queryset = queryset.filter(Q(enrollee__isnull=True) | Q(enrollee__owner_key=owner))
        return queryset
    try:
        meta.get_field("owner_key")
    except FieldDoesNotExist:
        raise ImproperlyConfigured(
            f"{meta.label} has no owner_key; set owner_lookup on the view") from None
    return queryset.filter(owner_key=owner)


def scope_request(queryset: Any, request: Any, *, lookup: str | None = None) -> Any:
    if not enabled():
        return queryset
    return scope(queryset, request_owner(request), lookup=lookup)


def peers(queryset: Any, obj: Any, *, lookup: str | None = None) -> Any:
    """Records with the same owner as ``obj`` (nothing when ``obj`` has no owner)."""
    if not enabled():
        return queryset
    return scope(queryset, getattr(obj, "owner_key", None), lookup=lookup)


def same_owner(*objects: Any) -> bool:
    """Whether every object belongs to one known owner (always true when scoping is off)."""
    if not enabled():
        return True
    keys = {getattr(o, "owner_key", None) for o in objects if o is not None}
    return len(keys) == 1 and None not in keys


def require_same_owner(*objects: Any) -> None:
    if not same_owner(*objects):
        raise InvalidInput("the records belong to different owners", code="owner_mismatch")


def required_owner(owner_key: str | None) -> str | None:
    """Validate an owner key passed to a service that creates owner-level records."""
    if enabled() and not owner_key:
        raise InvalidInput("owner_key is required", code="owner_required",
                           details={"owner_key": "required"})
    return _single(owner_key, "owner_key")


# --------------------------------------------------------------------------- tagging

_RELATED = ("enrollee", "device", "punch", "template", "session", "command", "consent",
            "attendance_day", "adjustment", "period", "endpoint", "schedule", "device_group")


def owner_of(obj: Any) -> str | None:
    """Owner of any package object, following its enrollee or device when needed."""
    if obj is None:
        return None
    key = getattr(obj, "owner_key", None)
    if key:
        return str(key)
    for name in _RELATED:
        if getattr(obj, f"{name}_id", None) is not None:
            key = getattr(getattr(obj, name, None), "owner_key", None)
            if key:
                return str(key)
    return None


def event_owner(kwargs: dict[str, Any]) -> str | None:
    """Owner of an event, from the model instances sent with its signal."""
    for name in ("punch", "attendance_day", "adjustment", "period", *_RELATED):
        obj = kwargs.get(name)
        if obj is not None:
            # an owned record without an owner stays untagged: do not guess from its device
            return obj.owner_key if hasattr(obj, "owner_key") else owner_of(obj)
    return None


def fill_owner(instance: Any) -> None:
    """``pre_save`` hook: tag a record that has no owner yet."""
    if instance.owner_key or not enabled():
        return
    name = instance._meta.model_name
    if name == "device":
        instance.owner_key = device_owner(instance.serial_number)
    elif name == "enrollee":
        instance.owner_key = enrollee_owner(instance)
    else:
        instance.owner_key = owner_of(instance)
