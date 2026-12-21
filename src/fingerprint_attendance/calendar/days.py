"""Resolves day type and expected shift together, for the processor and the calendar API."""

from __future__ import annotations

from datetime import date
from typing import Any

from ..conf import settings
from ..utils.timeutils import daterange
from .absences import leave_day, provided_absences
from .providers import DefaultCalendarProvider
from .types import DayInfo, ShiftInfo

ResolvedDay = tuple[DayInfo, "ShiftInfo | None"]


def resolve_days(calendar: Any, schedules: Any, enrollee: Any, start: date,
                 end: date) -> dict[date, ResolvedDay]:
    """``{date: (DayInfo, ShiftInfo | None)}``, loading calendar and roster once per range."""
    dates = daterange(start, end)
    default_calendar = isinstance(calendar, DefaultCalendarProvider)
    # a subclass that only overrides get_day_info() must still be asked day by day
    if default_calendar and type(calendar).get_day_info is DefaultCalendarProvider.get_day_info:
        infos = calendar.get_range(enrollee, start, end)[enrollee.pk]
    else:
        infos = {d: calendar.get_day_info(enrollee, d) for d in dates}
    if hasattr(schedules, "get_range"):
        shifts = schedules.get_range(enrollee, start, end)
    else:
        shifts = {d: schedules.get_expected_shift(enrollee, d) for d in dates}

    changed: set[date] = set()
    if settings.ROSTER_DEFINES_WORKDAYS:
        for day in dates:
            info, shift = infos[day], shifts.get(day)
            if shift is not None and info.day_type == "weekend":
                infos[day] = DayInfo(day, "workday", "", True, {"source": "roster"})
                changed.add(day)
            elif shift is None and info.day_type == "workday" and (
                    not hasattr(schedules, "has_roster") or schedules.has_roster(enrollee, day)):
                infos[day] = DayInfo(day, "off", "Not rostered", True, {"source": "roster"})

    # The default calendar already turned absences into leave days, except on weekend days that
    # the roster just made working days. Other calendar providers may not know about them.
    unchecked = [d for d in dates if infos[d].is_working and (d in changed
                                                              or not default_calendar)]
    if unchecked:
        absences = {**(calendar.leave.get_leaves(enrollee, start, end)
                       if default_calendar else {}),
                    **provided_absences(enrollee, start, end)}
        for day in unchecked:
            if day in absences:
                infos[day] = leave_day(day, absences[day])
    return {d: (infos[d], shifts.get(d)) for d in dates}
