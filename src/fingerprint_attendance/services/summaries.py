"""Totals per person for a date range: the hand-over to whatever comes after attendance."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from .. import owners
from ..exceptions import InvalidInput
from ..locks import LockBook
from ..registry import is_working_day_type
from ..utils import tabular
from ..utils.timeutils import daterange

MAX_DAYS = 400
ZERO, ONE = Decimal("0.00"), Decimal("1.00")
_NOT_PRESENT = {"absent", "off", "on_leave", ""}

_DAY_FIELDS = ("enrollee_id", "work_date", "first_in", "status", "statuses", "day_type",
               "is_paid", "credit", "worked_minutes", "worked_duration", "late_minutes",
               "early_leave_minutes", "overtime_minutes", "overtime_rest_day_minutes",
               "overtime_holiday_minutes", "absence_type", "absence_credit")

#: columns of the CSV/XLSX output, followed by one column per paid absence type
COLUMNS = ("employee_code", "display_name", "device_pin", "start_date", "end_date",
           "scheduled_days", "present_days", "total_credit", "paid_absence_credit",
           "unpaid_absences", "absent_days", "incomplete_days", "paid_holidays",
           "worked_minutes", "overtime_normal_minutes", "overtime_rest_day_minutes",
           "overtime_holiday_minutes", "late_count", "late_minutes", "early_leave_minutes",
           "missing_days", "locked")


def employee_code(employee: Any) -> str:
    from ..conf import settings

    field = settings.EMPLOYEE_LOOKUP_FIELD
    value: Any = employee
    for part in ("pk" if field == "pk" else field).split("__"):
        value = getattr(value, part, "")
    return str(value)


def _is_present(row: dict[str, Any]) -> bool:
    if row["status"] == "absent":
        return False
    if row["absence_type"]:  # part-day absences still have credit earned by working
        return (row["credit"] or ZERO) > (row["absence_credit"] or ZERO)
    return row["first_in"] is not None or row["status"] not in _NOT_PRESENT


def _add_day(total: dict[str, Any], row: dict[str, Any]) -> None:
    credit = row["credit"] if row["credit"] is not None else ZERO
    absence = row["absence_type"]
    absence_credit = row["absence_credit"]
    if not absence and row["status"] == "on_leave":  # computed before 0.2.0
        absence, absence_credit = "leave", ONE if row["is_paid"] else ZERO
    working = is_working_day_type(row["day_type"]) or row["day_type"] == "leave"
    present = _is_present(row)
    total["scheduled_days"] += working
    total["present_days"] += present
    total["total_credit"] += credit
    if absence and row["is_paid"]:
        bucket = total["paid_absences"].setdefault(absence, {"days": 0, "credit": ZERO})
        bucket["days"] += 1
        bucket["credit"] += absence_credit if absence_credit is not None else ONE
    elif absence:
        total["unpaid_absences"] += max(ONE - credit, ZERO)
    if row["status"] == "absent":
        total["absent_days"] += 1
        if not absence:
            total["unpaid_absences"] += max(ONE - credit, ZERO)
    total["incomplete_days"] += "incomplete" in (row["statuses"] or [])
    total["paid_holidays"] += row["day_type"] == "public_holiday" and row["is_paid"]
    minutes = row["worked_minutes"]
    if minutes is None and row["worked_duration"] is not None:
        minutes = int(row["worked_duration"].total_seconds() // 60)
    total["worked_minutes"] += minutes or 0
    total["overtime_minutes"]["normal"] += row["overtime_minutes"] or 0
    total["overtime_minutes"]["rest_day"] += row["overtime_rest_day_minutes"] or 0
    total["overtime_minutes"]["public_holiday"] += row["overtime_holiday_minutes"] or 0
    total["late_count"] += bool(row["late_minutes"]) or "late" in (row["statuses"] or [])
    total["late_minutes"] += row["late_minutes"] or 0
    total["early_leave_minutes"] += row["early_leave_minutes"] or 0


def _add_missing(total: dict[str, Any], enrollee: Any, missing: list[date]) -> None:
    """Working days without a stored result count as scheduled and are reported, not guessed."""
    from ..calendar.days import resolve_days
    from ..calendar.providers import get_calendar_provider, get_schedule_provider
    from ..processing.boundaries import get_day_boundary

    zone = get_day_boundary().zone_for(enrollee)

    def employed(day: date) -> bool:
        day_end = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=zone)
        day_start = datetime.combine(day, datetime.min.time(), tzinfo=zone)
        return enrollee.created_at < day_end and (
            enrollee.is_active or (enrollee.deactivated_at is not None
                                   and enrollee.deactivated_at > day_start))

    missing = [d for d in missing if employed(d)]
    if not missing:
        return
    days = resolve_days(get_calendar_provider(), get_schedule_provider(), enrollee, missing[0],
                        missing[-1])
    for day in missing:
        info = days[day][0]
        if info.is_working or info.day_type == "leave":
            total["scheduled_days"] += 1
            total["missing_days"] += 1


def summary(employees: Iterable[Any] | None, start: date, end: date, *,
            owner_key: Any = owners.ALL_OWNERS) -> list[dict[str, Any]]:
    """One row per person. ``employees`` may hold enrollees or employees; ``None`` means every
    enrollee who is active or has attendance in the range.

    ``paid_absences`` maps each type to days and credit. ``unpaid_absences`` is in days (a half
    day is ``0.50``) and includes days with status ``absent``. ``missing_days`` are working days
    without a computed result; it should be 0 before you use the totals.
    """
    from django.db.models import Q

    from ..models import AttendanceDay, Enrollee

    if end < start:
        raise InvalidInput("end is before start", details={"end": "before start"})
    if (end - start).days >= MAX_DAYS:
        raise InvalidInput(f"the range is limited to {MAX_DAYS} days", code="range_too_long")
    people = Enrollee.objects.select_related("employee").order_by("device_pin", "pk")
    if employees is None:
        with_days = AttendanceDay.objects.filter(work_date__range=(start, end))
        people = people.filter(Q(is_active=True) | Q(pk__in=with_days.values("enrollee")))
    else:
        items = list(employees)
        ids = [e.pk for e in items if isinstance(e, Enrollee)]
        employee_ids = [e.pk for e in items if not isinstance(e, Enrollee)]
        people = people.filter(Q(pk__in=ids) | Q(employee__in=employee_ids))
    persons = list(owners.scope(people, owner_key))

    dates = daterange(start, end)
    totals: dict[Any, dict[str, Any]] = {}
    seen: dict[Any, set[date]] = {}
    for person in persons:
        seen[person.pk] = set()
        totals[person.pk] = {
            "scheduled_days": 0, "present_days": 0, "total_credit": ZERO, "paid_absences": {},
            "unpaid_absences": ZERO, "absent_days": 0, "incomplete_days": 0, "paid_holidays": 0,
            "worked_minutes": 0,
            "overtime_minutes": {"normal": 0, "rest_day": 0, "public_holiday": 0},
            "late_count": 0, "late_minutes": 0, "early_leave_minutes": 0, "missing_days": 0}
    day_rows = AttendanceDay.objects.filter(work_date__range=(start, end))
    if employees is not None or owner_key is not owners.ALL_OWNERS:
        day_rows = day_rows.filter(enrollee__in=[p.pk for p in persons]) \
            if len(persons) <= 500 else owners.scope(day_rows, owner_key)
    for row in day_rows.order_by().values(*_DAY_FIELDS).iterator(chunk_size=2000):
        if row["enrollee_id"] in totals:
            _add_day(totals[row["enrollee_id"]], row)
            seen[row["enrollee_id"]].add(row["work_date"])

    locks = LockBook()
    result = []
    for person in persons:
        total = totals[person.pk]
        missing = [d for d in dates if d not in seen[person.pk]]
        if missing:
            _add_missing(total, person, missing)
        result.append({
            "enrollee": str(person.uuid), "employee_code": employee_code(person.employee),
            "display_name": person.display_name, "device_pin": person.device_pin,
            "start_date": start.isoformat(), "end_date": end.isoformat(), **total,
            "locked": len(locks.locked_dates(person.owner_key, start, end)) == len(dates)})
        if owners.enabled():
            result[-1]["owner_key"] = person.owner_key
    return result


def _flat(rows: list[dict[str, Any]]) -> tuple[list[str], list[list[Any]]]:
    types = sorted({t for row in rows for t in row["paid_absences"]})
    header = [*COLUMNS, *(f"paid_absence_{t}" for t in types)]
    table = []
    for row in rows:
        paid = row["paid_absences"]
        flat = {**row, "locked": "yes" if row["locked"] else "no",
                "paid_absence_credit": sum((v["credit"] for v in paid.values()), ZERO),
                "overtime_normal_minutes": row["overtime_minutes"]["normal"],
                "overtime_rest_day_minutes": row["overtime_minutes"]["rest_day"],
                "overtime_holiday_minutes": row["overtime_minutes"]["public_holiday"]}
        table.append([flat[c] for c in COLUMNS]
                     + [paid[t]["credit"] if t in paid else ZERO for t in types])
    return header, table


def summary_csv(rows: list[dict[str, Any]]) -> bytes:
    return tabular.to_csv(*_flat(rows))


def summary_xlsx(rows: list[dict[str, Any]]) -> bytes:
    return tabular.to_xlsx(*_flat(rows), sheet="Attendance summary")
