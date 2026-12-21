"""Default processor: first-in / last-out per work date.

Business rules (lateness, overtime, shifts, holidays) are not hard-coded: day types come from
the calendar provider, expected shifts from the schedule provider, statuses from
``STATUS_RULES``, and rounding, breaks, credit and overtime from ``AttendancePolicy``. Approved
adjustments are applied on top; punches are never changed.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

from django.db import transaction
from django.db.models import Q

from .. import payloads
from ..calendar.absences import absence_of
from ..calendar.days import ResolvedDay, resolve_days
from ..calendar.providers import get_calendar_provider, get_schedule_provider
from ..conf import settings
from ..constants import DayOrigin
from ..events import emit
from ..utils.timeutils import now
from .adjustments import applicable, apply_clock_times, apply_decisions, approved_adjustments
from .base import BaseAttendanceProcessor, EffectivePunch, StatusContext
from .policy import (
    PolicyBook,
    apply_to_shift,
    compute_credit,
    minutes_of,
    overtime,
    round_time,
    worked_time,
)


class FirstInLastOutProcessor(BaseAttendanceProcessor):
    version = "filo-2"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.calendar = get_calendar_provider()
        self.schedules = get_schedule_provider()
        self.policies = PolicyBook()
        self._days: dict[tuple[Any, date], ResolvedDay] = {}
        self._adjustments: dict[Any, list[Any]] = {}
        self._moved: dict[Any, list[tuple[datetime, int]]] = {}
        self._stored: dict[Any, dict[date, Any]] = {}

    # -- batching --------------------------------------------------------------------------
    def begin_batch(self) -> None:
        super().begin_batch()
        self.policies = PolicyBook()

    def process_days(self, enrollee: Any, days: Iterable[date], *,
                     create_empty: bool = False) -> list[Any]:
        dates = sorted(days)
        # read calendar, roster and adjustments once for a range, unless the dates are scattered
        if dates and (dates[-1] - dates[0]).days <= 4 * len(dates) + 7:
            start, end = dates[0], dates[-1]
            resolved = resolve_days(self.calendar, self.schedules, enrollee, start, end)
            self._days = {(enrollee.pk, d): value for d, value in resolved.items()}
            self._adjustments = {enrollee.pk: approved_adjustments(enrollee, start, end)}
            self._moved = {enrollee.pk: self._moved_punches(enrollee)}
            self._stored = {enrollee.pk: {d.work_date: d for d in enrollee.attendance_days.filter(
                work_date__range=(start, end))}}
            if hasattr(self.boundary, "preload"):
                self.boundary.preload(enrollee, start - timedelta(days=1), end)
        try:
            return super().process_days(enrollee, dates, create_empty=create_empty)
        finally:
            self._days, self._adjustments = {}, {}
            self._moved, self._stored = {}, {}

    def resolve_day(self, enrollee: Any, work_date: date) -> ResolvedDay:
        """Calendar day and expected shift (before policy changes)."""
        found = self._days.get((enrollee.pk, work_date))
        if found is None:
            found = resolve_days(self.calendar, self.schedules, enrollee, work_date,
                                 work_date)[work_date]
        return found

    @staticmethod
    def _moved_punches(enrollee: Any) -> list[tuple[datetime, int]]:
        from ..models import PunchAdjustment

        return [(when, punch_id) for when, punch_id in PunchAdjustment.objects.filter(
            punch__enrollee=enrollee, action="set_time").values_list("new_punched_at", "punch_id")
            if when is not None]

    # -- extension points ------------------------------------------------------------------
    def effective_punches(self, enrollee: Any, work_date: date) -> list[EffectivePunch]:
        """Punches in the day window, soft duplicates removed, punch adjustments applied."""
        from ..models import Punch, PunchAdjustment

        start, end = self.boundary.window(work_date, enrollee)
        # punches that an adjustment moves into this day may be recorded on any other day
        moved = self._moved.get(enrollee.pk)
        if moved is None:
            moved = self._moved_punches(enrollee)
        moved_here = [punch_id for when, punch_id in moved if start <= when < end]
        raw = list(Punch.objects.effective().filter(enrollee=enrollee)
                   .filter(Q(punched_at__gte=start, punched_at__lt=end) | Q(pk__in=moved_here))
                   .order_by("punched_at", "id"))
        adjustments: dict[int, list[Any]] = {}
        if raw:
            for adj in PunchAdjustment.objects.filter(punch__in=raw).order_by("created_at",
                                                                              "id"):
                adjustments.setdefault(adj.punch_id, []).append(adj)
        result = []
        for punch in raw:
            when, state, void = punch.punched_at, punch.state, False
            for adj in adjustments.get(punch.pk, []):
                if adj.action == "void":
                    void = True
                elif adj.action == "set_state" and adj.new_state:
                    state = adj.new_state
                elif adj.action == "set_time" and adj.new_punched_at:
                    when = adj.new_punched_at
            if void or not (start <= when < end):
                continue
            result.append(EffectivePunch(punch.pk, when, state, punch.source, punch.flag_list))
        result.sort(key=lambda p: (p.punched_at, p.punch_id))
        return result

    def build_context(self, enrollee: Any, work_date: date,
                      punches: list[EffectivePunch]) -> StatusContext:
        zone = self.zone_for(enrollee)
        day_info, shift = self.resolve_day(enrollee, work_date)
        policy = self.policies.select(enrollee, work_date, shift)
        shift = apply_to_shift(policy, shift)
        actual_in = punches[0].punched_at if punches else None
        actual_out = punches[-1].punched_at if len(punches) >= 2 else None
        first_in, last_out = actual_in, actual_out
        if policy is not None:
            if first_in is not None:
                first_in = round_time(first_in, policy.round_in_minutes, policy.round_in_mode,
                                      zone)
            if last_out is not None:
                last_out = round_time(last_out, policy.round_out_minutes, policy.round_out_mode,
                                      zone)
        absence = absence_of(day_info)
        return StatusContext(
            enrollee=enrollee, work_date=work_date, day_info=day_info, shift=shift,
            punches=punches, first_in=first_in, last_out=last_out,
            worked=worked_time(policy, shift, first_in, last_out), zone=zone, policy=policy,
            absence=absence, actual_in=actual_in, actual_out=actual_out,
            is_paid=day_info.is_paid, absence_type=absence.type if absence else "",
            absence_reference=absence.reference if absence else "")

    def apply_rules(self, ctx: StatusContext) -> None:
        for rule in settings.import_("STATUS_RULES") or []:
            outcome = rule(ctx)
            if outcome:
                for status in [outcome] if isinstance(outcome, str) else list(outcome):
                    if status not in ctx.statuses:
                        ctx.statuses.append(status)
            if ctx.stop:
                break

    # -- implementation --------------------------------------------------------------------
    def _punches_were_purged(self, existing: Any, punches: list[EffectivePunch],
                             enrollee: Any) -> bool:
        """Retention deleted punches this day was computed from: keep the stored result."""
        days = settings.RETENTION_PUNCHES_DAYS
        if days is None or existing is None or len(punches) >= existing.punch_count:
            return False
        start, _ = self.boundary.window(existing.work_date, enrollee)
        return bool(start < now() - timedelta(days=days))

    def process_day(self, enrollee: Any, work_date: date, *, create_empty: bool = False) -> Any:
        from ..models import AttendanceDay

        if self.is_locked(enrollee, work_date):
            return None
        pending = self._adjustments.get(enrollee.pk)
        if pending is None:
            pending = approved_adjustments(enrollee, work_date, work_date)
        adjustments = applicable(pending, work_date, self.resolve_day(enrollee, work_date)[0]) \
            if pending else []
        recorded = self.effective_punches(enrollee, work_date)
        stored = self._stored.get(enrollee.pk)
        existing = stored.get(work_date) if stored is not None else AttendanceDay.objects.filter(
            enrollee=enrollee, work_date=work_date).first()
        if not recorded and existing is None and not create_empty and not adjustments:
            return None
        if self._punches_were_purged(existing, recorded, enrollee):
            return None
        punches = apply_clock_times(recorded, adjustments, work_date, self.zone_for(enrollee))
        ctx = self.build_context(enrollee, work_date, punches)
        self.apply_rules(ctx)
        compute_credit(ctx)
        apply_decisions(ctx, adjustments)
        values = self._values(ctx, recorded, adjustments)
        with transaction.atomic():
            if existing is None:  # or created by another process in the meantime
                day, _ = AttendanceDay.objects.update_or_create(
                    enrollee=enrollee, work_date=work_date, defaults=values)
            else:
                day = existing
                for name, value in values.items():
                    setattr(day, name, value)
                day.enrollee = enrollee
                day.save()
        emit("attendance_computed", payloads.attendance_day_payload(day), attendance_day=day)
        return day

    def _values(self, ctx: StatusContext, recorded: list[EffectivePunch],
                adjustments: list[Any]) -> dict[str, Any]:
        normal, rest_day, holiday = overtime(ctx)
        extra = {**ctx.extra, "punch_ids": [p.punch_id for p in recorded]}
        if adjustments:
            extra["adjustment_ids"] = [str(a.uuid) for a in adjustments]
        if ctx.policy is not None and ctx.policy.paid_break_minutes:
            extra["paid_break_minutes"] = ctx.policy.paid_break_minutes
        if adjustments:
            origin: str = DayOrigin.ADJUSTMENT
        elif recorded:
            origin = DayOrigin.PUNCH
        else:
            origin = DayOrigin.ABSENCE if ctx.absence is not None else ""
        rounded = ctx.policy is not None  # store the real clock times, not the rounded ones
        return {
            "first_in": (ctx.actual_in if rounded else None) or ctx.first_in,
            "last_out": (ctx.actual_out if rounded else None) or ctx.last_out,
            "worked_duration": ctx.worked,
            "punch_count": len(recorded),
            "status": ctx.statuses[0] if ctx.statuses else "",
            "statuses": ctx.statuses,
            "day_type": ctx.day_info.day_type,
            "day_label": ctx.day_info.label[:200],
            "is_paid": ctx.is_paid,
            "expected_shift": ctx.shift.to_dict() if ctx.shift else None,
            "computed_at": now(),
            "processor_version": self.version,
            "credit": ctx.credit,
            "worked_minutes": minutes_of(ctx.worked),
            "late_minutes": int(ctx.extra.get("late_by_seconds") or 0) // 60,
            "early_leave_minutes": int(ctx.extra.get("early_by_seconds") or 0) // 60,
            "overtime_minutes": normal,
            "overtime_rest_day_minutes": rest_day,
            "overtime_holiday_minutes": holiday,
            "origin": origin,
            "absence_type": ctx.absence_type[:64],
            "absence_credit": ctx.absence_credit if ctx.absence_type else None,
            "absence_reference": ctx.absence_reference[:100],
            "policy": ctx.policy,
            "policy_version": ctx.policy.label if ctx.policy is not None else "",
            "extra": extra,
        }
