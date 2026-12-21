"""Attendance processing entry points: recompute, calendar changes, absence generation."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

from .. import owners
from ..conf import settings
from ..events import emit
from ..processing.base import get_processor
from ..utils.logging import get_logger
from ..utils.timeutils import now

logger = get_logger(__name__)


def process_pairs(pairs: Iterable[tuple[Any, Any]], *, create_empty: bool = False) -> int:
    processor = get_processor()
    if processor is None:
        return 0
    normalised = [(int(e), d if isinstance(d, date) else date.fromisoformat(str(d)))
                  for e, d in pairs]
    if create_empty:
        return processor.process_pairs(normalised, create_empty=True)
    return processor.process_pairs(normalised)


def recompute(*, start: date, end: date, enrollee_ids: Iterable[int] | None = None) -> int:
    from ..models import Enrollee

    processor = get_processor()
    if processor is None:
        return 0
    enrollees = Enrollee.objects.filter(pk__in=list(enrollee_ids)) if enrollee_ids is not None \
        else None
    return processor.recompute(start=start, end=end, enrollees=enrollees)


def calendar_changed(start: date, end: date, *, enrollee_ids: Iterable[int] | None = None,
                     reason: str = "", owner_key: str | None = None) -> None:
    """Tell the package that holidays / leave / schedules changed for a date range.

    Call it from your HR system integration; the DB providers call it automatically. With
    owner scoping, pass ``owner_key`` (and no ids) for a change that concerns a whole owner.
    """
    if enrollee_ids is None and owner_key and owners.enabled():
        from ..models import Enrollee

        enrollee_ids = Enrollee.objects.filter(owner_key=owner_key).values_list("pk", flat=True)
    ids = sorted({int(i) for i in enrollee_ids}) if enrollee_ids is not None else None
    body = {"start_date": start.isoformat(), "end_date": end.isoformat(),
            "enrollee_ids": ids, "reason": reason}
    if owners.enabled():
        body["owner_key"] = owner_key
    emit("calendar_changed", body, start_date=start, end_date=end, enrollee_ids=ids)
    if not settings.RECOMPUTE_ON_CALENDAR_CHANGE or not settings.ATTENDANCE_PROCESSOR:
        return
    from ..tasks.backends import enqueue

    enqueue("fingerprint_attendance.tasks.jobs.recompute_attendance", start.isoformat(),
            end.isoformat(), ids)


def generate_absences(day: date | None = None, *, force: bool = False) -> int:
    """Create/refresh AttendanceDay rows for every active enrollee on ``day`` (default:
    yesterday), so working days without punches become ``absent``."""
    from ..models import Enrollee

    processor = get_processor()
    if processor is None or not settings.ABSENCE_GENERATION_ENABLED:
        return 0
    current = now()
    count = 0
    early = False
    processor.begin_batch()
    for enrollee in Enrollee.objects.filter(is_active=True):
        zone = processor.zone_for(enrollee)
        local_now = current.astimezone(zone)
        work_date = day or local_now.date() - timedelta(days=1)
        if not force and local_now < datetime.combine(work_date, settings.ABSENCE_CUTOFF_TIME,
                                                      tzinfo=zone):
            early = True
            continue
        day_end = datetime.combine(work_date + timedelta(days=1), datetime.min.time(),
                                   tzinfo=zone)
        if enrollee.created_at >= day_end:
            continue
        count += len(processor.process_days(enrollee, [work_date], create_empty=True))
    if early:
        logger.info("Not generating absences before the cut-off (%s)", day or "yesterday")
    return count
