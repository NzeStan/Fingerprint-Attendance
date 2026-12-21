"""Approved absences supplied by the host application (``ABSENCE_PROVIDER``).

``LEAVE_PROVIDER`` (0.1.0) keeps working. Both feed the same place, the calendar provider, so
an approved absence always becomes a ``leave`` day and is never reported as ``absent``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

from ..conf import settings
from .types import DayInfo, LeaveInfo

ONE = Decimal("1")
#: marks days that came from ``ABSENCE_PROVIDER`` in ``DayInfo.metadata``
SOURCE = "absence_provider"


@dataclass(frozen=True)
class AbsenceInfo:
    """One approved absence on one date. Two entries for a date (two half days) are added up."""

    date: date
    type: str = "leave"
    #: attendance credit; ``None`` means 1 when paid and 0 when unpaid
    credit: Decimal | None = None
    paid: bool = True
    reference: str = ""
    label: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def effective_credit(self) -> Decimal:
        if self.credit is None:
            return ONE if self.paid else Decimal("0")
        return Decimal(str(self.credit))


class BaseAbsenceProvider:
    def get_absences(self, employee: Any, start: date,
                     end: date) -> Iterable[AbsenceInfo | Mapping[str, Any]]:
        """Approved absences and official assignments of ``employee`` between two dates
        (inclusive): :class:`AbsenceInfo` objects, or mappings with the same keys."""
        raise NotImplementedError


class NullAbsenceProvider(BaseAbsenceProvider):
    """Default: no absences beyond the package's own holidays and ``LEAVE_PROVIDER``."""

    def get_absences(self, employee: Any, start: date,
                     end: date) -> Iterable[AbsenceInfo | Mapping[str, Any]]:
        return ()


def get_absence_provider() -> Any:
    obj = settings.import_("ABSENCE_PROVIDER")
    return obj() if isinstance(obj, type) else obj


def provided_absences(enrollee: Any, start: date, end: date) -> dict[date, LeaveInfo]:
    """``ABSENCE_PROVIDER`` results per date, in the form the calendar provider uses."""
    provider = get_absence_provider()
    if enrollee is None or isinstance(provider, NullAbsenceProvider):
        return {}
    by_date: dict[date, list[AbsenceInfo]] = {}
    for item in provider.get_absences(enrollee.employee, start, end) or ():
        info = item if isinstance(item, AbsenceInfo) else AbsenceInfo(**item)
        if start <= info.date <= end:
            by_date.setdefault(info.date, []).append(info)
    result = {}
    for day, items in by_date.items():
        first = items[0]
        result[day] = LeaveInfo(
            day, first.type, first.label or first.type.replace("_", " ").capitalize(),
            any(i.paid for i in items),
            {**first.metadata, "source": SOURCE},
            credit=min(sum((i.effective_credit for i in items), Decimal("0")), ONE),
            reference=first.reference)
    return result


def leave_day(day: date, leave: LeaveInfo) -> DayInfo:
    """The calendar day for an absence. Credit and reference travel in ``metadata``."""
    metadata: dict[str, Any] = {"leave_type": leave.leave_type, **leave.metadata}
    if leave.credit is not None:
        metadata["credit"] = str(leave.credit)
    if leave.reference:
        metadata["reference"] = leave.reference
    return DayInfo(day, "leave", leave.label, leave.is_paid, metadata)


def absence_of(day_info: Any) -> AbsenceInfo | None:
    """The absence behind a resolved calendar day, if it is one."""
    if day_info is None or day_info.day_type != "leave":
        return None
    meta = day_info.metadata or {}
    credit = meta.get("credit")
    return AbsenceInfo(day_info.date, str(meta.get("leave_type") or "leave"),
                       Decimal(str(credit)) if credit is not None else None, day_info.is_paid,
                       str(meta.get("reference") or ""), day_info.label)
