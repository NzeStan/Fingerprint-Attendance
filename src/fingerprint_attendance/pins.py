"""Device PIN generation and validation. Set ``PIN_GENERATOR`` to any
``callable(employee) -> str``."""

from __future__ import annotations

from typing import Any

from django.db.models import BigIntegerField, Max, Q
from django.db.models.functions import Cast

from . import owners
from .conf import settings
from .exceptions import InvalidInput


def _max_numeric(queryset: Any, field: str) -> int:
    value = (queryset.filter(**{f"{field}__regex": r"^[0-9]+$"})
             .annotate(n=Cast(field, BigIntegerField())).aggregate(m=Max("n"))["m"])
    return int(value or 0)


def _retired(owner_key: str | None) -> Any:
    """Retired PINs of an owner, and those retired before owner scoping was turned on."""
    from .models import RetiredPin

    rows = RetiredPin.objects.all()
    if owners.enabled():
        rows = rows.filter(Q(owner_key=owner_key) | Q(owner_key__isnull=True))
    return rows


def sequential_pin(employee: Any = None) -> str:
    """Next number after the highest numeric PIN ever issued (retired PINs included unless
    ``PIN_REUSE_ALLOWED``). With owner scoping, each owner has its own sequence."""
    from .models import Enrollee

    owner_key = owners.employee_owner(employee)
    enrollees = Enrollee.objects.all()
    if owners.enabled() and employee is not None:
        enrollees = enrollees.filter(owner_key=owner_key)
    highest = _max_numeric(enrollees, "device_pin")
    if not settings.PIN_REUSE_ALLOWED:
        highest = max(highest, _max_numeric(_retired(owner_key), "pin"))
    return str(max(highest + 1, int(settings.PIN_START)))


def employee_field_pin(employee: Any) -> str:
    """Use an employee attribute (``PIN_SOURCE_FIELD`` or ``EMPLOYEE_LOOKUP_FIELD``)."""
    field = settings.PIN_SOURCE_FIELD or settings.EMPLOYEE_LOOKUP_FIELD
    value: Any = employee
    for part in field.split("__"):
        value = getattr(value, part)
    return str(value).strip()


def generate_pin(employee: Any) -> str:
    generator = settings.import_("PIN_GENERATOR")
    return str(generator(employee)).strip()


def validate_pin(pin: str, *, exclude_enrollee: Any = None,
                 owner_key: str | None = None) -> str:
    from .models import Enrollee

    pin = str(pin).strip()
    if not pin:
        raise InvalidInput("PIN is empty", details={"field": "device_pin"})
    if len(pin) > settings.PIN_MAX_LENGTH:
        raise InvalidInput(f"PIN longer than {settings.PIN_MAX_LENGTH} characters",
                           details={"field": "device_pin"})
    if settings.PIN_NUMERIC_ONLY and not pin.isdigit():
        raise InvalidInput("PIN must be numeric", details={"field": "device_pin"})
    if any(ch in pin for ch in "\t\r\n= "):
        raise InvalidInput("PIN contains invalid characters", details={"field": "device_pin"})
    if owners.enabled() and owner_key is None and exclude_enrollee is not None:
        owner_key = exclude_enrollee.owner_key
    clash = Enrollee.objects.filter(device_pin=pin)
    if owners.enabled():
        clash = clash.filter(owner_key=owner_key)
    if exclude_enrollee is not None:
        clash = clash.exclude(pk=exclude_enrollee.pk)
    if clash.exists():
        raise InvalidInput("PIN already in use", code="pin_in_use",
                           details={"field": "device_pin"})
    if not settings.PIN_REUSE_ALLOWED and _retired(owner_key).filter(pin=pin).exists():
        raise InvalidInput("PIN belonged to a deleted enrollee and cannot be reused",
                           code="pin_retired", details={"field": "device_pin"})
    return pin
