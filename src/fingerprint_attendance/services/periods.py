"""Locking attendance periods, so that closed results stop changing."""

from __future__ import annotations

from datetime import date
from typing import Any

from django.db import transaction

from .. import owners, payloads
from ..constants import PeriodStatus
from ..events import emit
from ..exceptions import InvalidInput, NotAllowed
from ..utils.timeutils import now
from .audit import log_action


def _pk(by: Any) -> Any:
    from .adjustments import _user

    return _user(by)


def _check_overlap(start: date, end: date, owner_key: str | None, exclude: Any = None) -> None:
    from ..models import AttendancePeriod

    rows = AttendancePeriod.objects.filter(status=PeriodStatus.LOCKED, start_date__lte=end,
                                           end_date__gte=start)
    if owners.enabled():
        rows = rows.filter(owner_key=owner_key)
    if exclude is not None:
        rows = rows.exclude(pk=exclude.pk)
    other = rows.first()
    if other is not None:
        raise InvalidInput(f"overlaps the locked period {other.start_date} to {other.end_date}",
                           code="period_overlap", details={"period": str(other.uuid)})


def lock_period(start: date, end: date, *, owner_key: str | None = None, name: str = "",
                by: Any = None, note: str = "", metadata: dict[str, Any] | None = None) -> Any:
    """Lock a date range. Its attendance days no longer change, adjustments for it are
    refused, and punches that arrive later are stored with the ``locked_period`` flag."""
    from ..models import AttendancePeriod

    if end < start:
        raise InvalidInput("end is before start", details={"end_date": "before start_date"})
    owner_key = owners.required_owner(owner_key)
    with transaction.atomic():
        _check_overlap(start, end, owner_key)
        period = AttendancePeriod.objects.create(
            owner_key=owner_key, name=name, start_date=start, end_date=end, note=note,
            status=PeriodStatus.LOCKED, locked_at=now(), locked_by=_pk(by),
            metadata=metadata or {})
        log_action("period.lock", actor=by, obj=period, metadata={"note": note})
    emit("period_locked", payloads.period_payload(period), period=period)
    return period


def _locked_row(period: Any) -> Any:
    return type(period).objects.select_for_update().get(pk=period.pk)


def relock_period(period: Any, *, by: Any = None, note: str = "") -> Any:
    """Lock an unlocked period again."""
    with transaction.atomic():
        current = _locked_row(period)
        if current.status == PeriodStatus.LOCKED:
            raise NotAllowed("the period is already locked", code="invalid_transition")
        _check_overlap(current.start_date, current.end_date, current.owner_key, current)
        current.status = PeriodStatus.LOCKED
        current.locked_at, current.locked_by = now(), _pk(by)
        current.note = note or current.note
        current.save()
        log_action("period.lock", actor=by, obj=current, metadata={"note": note})
    emit("period_locked", payloads.period_payload(current), period=current)
    return current


def unlock_period(period: Any, *, by: Any = None, note: str = "", recompute: bool = False) -> Any:
    """Unlock a period. With ``recompute=True`` its days are recomputed afterwards, which takes
    in punches that arrived while it was locked."""
    with transaction.atomic():
        current = _locked_row(period)
        if current.status != PeriodStatus.LOCKED:
            raise NotAllowed("the period is not locked", code="invalid_transition")
        current.status = PeriodStatus.UNLOCKED
        current.unlocked_at, current.unlocked_by = now(), _pk(by)
        current.note = note or current.note
        current.save()
        log_action("period.unlock", actor=by, obj=current,
                   metadata={"note": note, "recompute": recompute})
    emit("period_unlocked", payloads.period_payload(current), period=current)
    if recompute:
        from ..models import Enrollee
        from ..tasks.backends import enqueue

        ids = None
        if owners.enabled():
            ids = list(owners.scope(Enrollee.objects.all(), current.owner_key)
                       .values_list("pk", flat=True))
        enqueue("fingerprint_attendance.tasks.jobs.recompute_attendance",
                current.start_date.isoformat(), current.end_date.isoformat(), ids)
    return current
