"""Applies approved adjustments on top of the punches during day processing."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..registry import adjustment_types
from .base import EffectivePunch, StatusContext
from .policy import status_credit, to_credit

#: statuses that describe what an approved adjustment has just explained
REPLACED = frozenset({"absent", "incomplete", "off", "on_leave"})


def approved_adjustments(enrollee: Any, start: date, end: date) -> list[Any]:
    from ..constants import AdjustmentStatus
    from ..models import AttendanceAdjustment

    return list(AttendanceAdjustment.objects.filter(
        enrollee=enrollee, status=AdjustmentStatus.APPROVED, start_date__lte=end,
        end_date__gte=start).order_by("decided_at", "id"))


def applicable(adjustments: list[Any], day: date, day_info: Any) -> list[Any]:
    """Adjustments for ``day``. A request for several dates skips rest days and holidays inside
    the range; a request for exactly one date always applies."""
    off = not day_info.is_working and day_info.day_type != "leave"
    return [a for a in adjustments if a.start_date <= day <= a.end_date
            and not (off and a.start_date != a.end_date)]


def apply_clock_times(punches: list[EffectivePunch], adjustments: list[Any], day: date,
                      zone: ZoneInfo) -> list[EffectivePunch]:
    """Use the approved clock-in/out. Punches outside an approved time are ignored; a clock-out
    not later than the clock-in (or the first punch) is on the next day."""
    for adjustment in adjustments:
        if adjustment.clock_in is not None:
            start = datetime.combine(day, adjustment.clock_in, tzinfo=zone)
            punches = [_virtual(start, "check_in"),
                       *(p for p in punches if p.punched_at > start)]
        if adjustment.clock_out is not None:
            end = datetime.combine(day, adjustment.clock_out, tzinfo=zone)
            if punches and end <= punches[0].punched_at:
                end = datetime.combine(day + timedelta(days=1), adjustment.clock_out, tzinfo=zone)
            punches = [*(p for p in punches if p.punched_at < end), _virtual(end, "check_out")]
    return punches


def _virtual(when: datetime, state: str) -> EffectivePunch:
    return EffectivePunch(0, when, state, "adjustment", ["adjustment"])


def apply_decisions(ctx: StatusContext, adjustments: list[Any]) -> None:
    """Status, credit and paid flag, after the status rules and policy have run."""
    for adjustment in adjustments:
        entry = adjustment_types.get(adjustment.adjustment_type)
        meta = entry.meta if entry is not None else {}
        status = adjustment.proposed_status or meta.get("status") or ""
        credit = adjustment.credit
        if credit is None and not adjustment.proposed_status:
            credit = meta.get("credit")
        if credit is None and status and adjustment.clock_in is None \
                and adjustment.clock_out is None:
            credit = status_credit(status, worked=True)
        if credit is not None:
            ctx.credit = to_credit(credit)
            if not status and ctx.credit and set(ctx.statuses[:1]) & REPLACED:
                status = "present"
        if status:
            ctx.statuses = [status, *(s for s in ctx.statuses if s not in REPLACED
                                      and s != status)]
            for excused, key in (("late", "late_by_seconds"), ("early_leave", "early_by_seconds")):
                if excused != status:  # the approved status explains the missing time
                    ctx.statuses = [s for s in ctx.statuses if s != excused]
                    ctx.extra.pop(key, None)
        if adjustment.is_paid is not None:
            ctx.is_paid = adjustment.is_paid
        if meta.get("absence"):
            ctx.absence_type = adjustment.adjustment_type
            ctx.absence_credit = ctx.credit
            ctx.absence_reference = adjustment.reference
        elif status and status != "on_leave":
            ctx.absence_type, ctx.absence_credit, ctx.absence_reference = "", None, ""
