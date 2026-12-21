"""Period lock lookups. Locking and unlocking live in :mod:`.services.periods`."""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from . import owners
from .exceptions import PeriodLocked


class LockBook:
    """Locked ranges per owner, read once and kept for one batch of work."""

    def __init__(self) -> None:
        self._ranges: dict[str | None, list[tuple[date, date]]] = {}

    def ranges(self, owner_key: str | None) -> list[tuple[date, date]]:
        key = owner_key if owners.enabled() else None
        if key not in self._ranges:
            from .constants import PeriodStatus
            from .models import AttendancePeriod

            periods = AttendancePeriod.objects.filter(status=PeriodStatus.LOCKED)
            if owners.enabled():
                periods = periods.filter(owner_key=key) if key else periods.none()
            self._ranges[key] = list(periods.order_by("start_date")
                                     .values_list("start_date", "end_date"))
        return self._ranges[key]

    def is_locked(self, owner_key: str | None, day: date) -> bool:
        return any(start <= day <= end for start, end in self.ranges(owner_key))

    def locked_dates(self, owner_key: str | None, start: date, end: date) -> list[date]:
        days = set()
        for low, high in self.ranges(owner_key):
            day = max(low, start)
            while day <= min(high, end):
                days.add(day)
                day += timedelta(days=1)
        return sorted(days)


def is_locked(owner_key: str | None, day: date) -> bool:
    return LockBook().is_locked(owner_key, day)


def require_unlocked(owner_key: str | None, start: date, end: date | None = None, *,
                     book: LockBook | None = None) -> None:
    """Raise :class:`PeriodLocked` when any date in the range is locked."""
    locked = (book or LockBook()).locked_dates(owner_key, start, end or start)
    if locked:
        raise PeriodLocked(f"{locked[0].isoformat()} is in a locked period",
                           details={"locked_dates": [d.isoformat() for d in locked[:31]]})


def guard_day_save(instance: Any) -> None:
    """``pre_save`` on AttendanceDay: the last line of defence, which also covers custom
    processors and direct ORM writes."""
    if is_locked(instance.owner_key, instance.work_date):
        raise PeriodLocked(f"{instance.work_date} is in a locked period")
