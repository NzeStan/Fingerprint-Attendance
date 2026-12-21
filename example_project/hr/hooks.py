from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def device_name(employee: Any) -> str:
    """EMPLOYEE_DISPLAY_FIELD callable: 'LASTNAME F.' fits small device screens."""
    return f"{employee.last_name.upper()} {employee.first_name[:1]}."


def log_backlog(event: str, payload: dict[str, Any]) -> None:
    """HOOKS entry: a device came back online with a backlog; refresh reports here."""
    logger.info("backlog of %s punches from %s covering %s..%s", payload["count"],
                (payload.get("device") or {}).get("serial_number"), payload["start_date"],
                payload["end_date"])


def leave_changed(instance: Any, **kwargs: Any) -> None:
    """Leave was added, changed or removed: recompute the days it covers (not locked ones)."""
    from fingerprint_attendance import services
    from fingerprint_attendance.models import Enrollee

    enrollee = Enrollee.objects.filter(employee=instance.employee_id).first()
    if enrollee is not None:
        services.calendar_changed(instance.start, instance.end, enrollee_ids=[enrollee.pk],
                                  owner_key=enrollee.owner_key)
